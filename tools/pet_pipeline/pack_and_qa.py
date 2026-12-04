"""Pack aligned actions into WebP atlases and pet.json, then run automated QA."""

from __future__ import annotations

import json
import math
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import jsonschema
import numpy as np
from PIL import Image, ImageDraw
from PySide6.QtGui import QImageReader

from shiyi_desktop_pet._animation_atlas import _overlay_only_action
from shiyi_desktop_pet._pet_manifest import _load_manifest
from shiyi_desktop_pet._pet_pack_files import (
    _MAX_ATLAS_BYTES,
    _MAX_ATLAS_DIMENSION,
    _MAX_ATLAS_PIXELS,
    _MAX_ATLASES,
    _MAX_DECODED_PIXELS,
    _MAX_MANIFEST_BYTES,
    _read_manifest,
)

from .align import AlignedAction, measure_body_motion
from .spec import ActionSpec, PetSpec
from .video_extract import extract_synced_audio

REPO_ROOT = Path(__file__).resolve().parents[2]
_QT_DEFAULT_ALLOCATION_MIB = 256


def _make_checker(size: tuple[int, int], tile: int = 12) -> Image.Image:
    w, h = size
    yy, xx = np.indices((h, w))
    grid = ((xx // tile) + (yy // tile)) % 2
    arr = np.where(grid[:, :, None] == 0, 212, 178).astype(np.uint8)
    rgb = np.repeat(arr, 3, axis=2)
    return Image.fromarray(rgb, mode="RGB")


def _render_contact_sheet(
    action_name: str,
    frames: tuple[Image.Image, ...],
    metrics_text: str,
    bg_mode: str,
    out_path: Path,
    cols: int = 8,
) -> None:
    if not frames:
        return
    cw, ch = frames[0].size
    n = len(frames)
    rows = math.ceil(n / cols)
    banner_h = 34
    pad = 4
    sheet_w = cols * (cw + pad) + pad
    sheet_h = banner_h + rows * (ch + pad) + pad

    if bg_mode == "checker":
        canvas = _make_checker((sheet_w, sheet_h), tile=12)
    elif bg_mode == "light":
        canvas = Image.new("RGB", (sheet_w, sheet_h), (243, 246, 250))
    else:
        canvas = Image.new("RGB", (sheet_w, sheet_h), (27, 31, 39))

    draw = ImageDraw.Draw(canvas)
    draw.rectangle([0, 0, sheet_w, banner_h], fill=(20, 24, 32))
    draw.text((10, 9), f"{action_name} [{bg_mode}] | {metrics_text}", fill=(240, 244, 248))

    for idx, frame in enumerate(frames):
        r, c = divmod(idx, cols)
        x = pad + c * (cw + pad)
        y = banner_h + pad + r * (ch + pad)
        canvas.paste(frame, (x, y), frame)
        draw.rectangle([x, y, x + 24, y + 16], fill=(15, 18, 24))
        draw.text((x + 4, y + 2), f"{idx:02d}", fill=(255, 255, 255))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path)


def _save_animated_previews(
    action_name: str,
    frames: tuple[Image.Image, ...],
    durations: list[int],
    qa_dir: Path,
    suffix: str,
) -> None:
    qa_dir.mkdir(parents=True, exist_ok=True)
    # Animated RGBA WebP (best fidelity for desktop transparency)
    webp_path = qa_dir / f"{action_name}_{suffix}.webp"
    frames[0].save(
        webp_path,
        save_all=True,
        append_images=list(frames[1:]),
        duration=durations,
        loop=0,
        lossless=False,
        quality=90,
        method=4,
    )
    # Animated GIF on clean dark desktop backdrop for universal viewer playback
    bg_frames = []
    for f in frames:
        bg = Image.new("RGB", f.size, (32, 37, 46))
        bg.paste(f, (0, 0), f)
        bg_frames.append(bg.convert("P", palette=Image.Palette.ADAPTIVE, colors=256))
    gif_path = qa_dir / f"{action_name}_{suffix}.gif"
    bg_frames[0].save(
        gif_path,
        save_all=True,
        append_images=bg_frames[1:],
        duration=durations,
        loop=0,
        optimize=False,
    )


def _verify_qt_webp(webp_path: Path, expected_size: tuple[int, int]) -> dict[str, Any]:
    try:
        from PySide6.QtGui import QImage

        qimg = QImage(str(webp_path))
        ok = (
            not qimg.isNull()
            and qimg.width() == expected_size[0]
            and qimg.height() == expected_size[1]
            and qimg.hasAlphaChannel()
        )
        return {
            "checked": True,
            "ok": ok,
            "width": qimg.width(),
            "height": qimg.height(),
            "has_alpha": qimg.hasAlphaChannel(),
        }
    except Exception as exc:
        return {"checked": False, "ok": False, "error": str(exc)}


def _check_corners_transparent(frames: tuple[Image.Image, ...]) -> bool:
    for f in frames:
        a = np.asarray(f.getchannel("A"))
        if int(a[0, 0]) != 0 or int(a[0, -1]) != 0 or int(a[-1, 0]) != 0 or int(a[-1, -1]) != 0:
            return False
    return True


def _durations_for(action: ActionSpec, frame_count: int) -> list[int]:
    if action.frame_durations is not None:
        return list(action.frame_durations)
    return [action.frame_ms or 120] * frame_count


def _default_forms(spec: PetSpec) -> dict[str, Any]:
    body_actions = [
        action for action in spec.actions if not spec.is_overlay_action(action)
    ]
    actions = {(action.role, action.direction): action.name for action in body_actions}
    try:
        idle = actions["idle", None]
        right = actions["move", "right"]
        left = actions["move", "left"]
    except KeyError as error:
        raise ValueError("default form must define idle and both move directions") from error
    form = {
        "label": spec.display_name,
        "idleAction": idle,
        "moveRightAction": right,
        "moveLeftAction": left,
        "representativeAction": idle,
        "interactionActions": [action.name for action in body_actions if action.role == "interaction"],
    }
    if gaze := actions.get(("gaze", None)):
        form["gazeAction"] = gaze
    return {spec.default_form: form}


def _write_atlas(
    path: Path,
    size: tuple[int, int],
    spec: PetSpec,
    atlas_key: str,
    owners: dict[str, tuple[str, int, int]],
    aligned_actions: dict[str, AlignedAction],
) -> None:
    cw, ch = spec.atlas.cell_width, spec.atlas.cell_height
    cols = spec.atlas.columns_per_row
    with closing(Image.new("RGBA", size)) as sheet:
        for name, (key, row, _) in owners.items():
            if key != atlas_key:
                continue
            for idx, frame in enumerate(aligned_actions[name].frames):
                dr, dc = divmod(idx, cols)
                sheet.paste(frame, (dc * cw, (row + dr) * ch))
        sheet.save(
            path,
            format="WEBP",
            lossless=spec.atlas.webp_lossless,
            quality=spec.atlas.webp_quality,
            method=4 if spec.atlas.pixel_ratio > 1.0 else 6,
        )


def _verify_atlas(
    path: Path,
    size: tuple[int, int],
    spec: PetSpec,
    atlas_key: str,
    body_locations: tuple[tuple[int, int], ...],
) -> dict[str, Any]:
    cw, ch = spec.atlas.cell_width, spec.atlas.cell_height
    cols = spec.atlas.columns_per_row
    pillow_error = None
    try:
        with closing(Image.open(path)) as decoded:
            decoded.load()
            if decoded.size != size or decoded.mode != "RGBA":
                raise ValueError("atlas must have the expected size and RGBA mode")
            for start_row, frames in body_locations:
                for index in range(frames):
                    row, column = divmod(start_row * cols + index, cols)
                    x, y = column * cw, row * ch
                    cell = decoded.crop((x, y, x + cw, y + ch))
                    if cell.getchannel("A").getbbox() is None:
                        raise ValueError(f"atlas {atlas_key} body cell at row {row} column {column} is empty")
            pillow_ok = True
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        pillow_ok = False
        pillow_error = str(exc)
    return {
        "path": str(path),
        "size": list(size),
        "bytes": path.stat().st_size,
        "decoded_pixels": size[0] * size[1],
        "pillow_ok": pillow_ok,
        "pillow_error": pillow_error,
        "qt_webp": _verify_qt_webp(path, size),
    }


def _resolve_alias(action: str, aliases: dict[str, str]) -> str:
    visited = set()
    source = action
    while source in aliases:
        if source in visited:
            raise ValueError(f"{action} does not resolve to an atlas source: {source}")
        visited.add(source)
        source = aliases[source]
    return source


def pack_and_verify(
    spec: PetSpec,
    aligned_actions: dict[str, AlignedAction],
    *,
    skip_previews: bool = False,
) -> dict[str, Any]:
    forms_json = spec.forms if spec.forms is not None else _default_forms(spec)
    cw, ch = spec.atlas.cell_width, spec.atlas.cell_height
    cols = spec.atlas.columns_per_row
    if min(cw, ch, cols, spec.atlas.max_rows_per_atlas) < 1:
        raise ValueError("atlas dimensions, columns_per_row, and max_rows_per_atlas must be positive")
    sheet_w = cols * cw
    if sheet_w > _MAX_ATLAS_DIMENSION:
        raise ValueError(f"atlas width exceeds {_MAX_ATLAS_DIMENSION:,} px; reduce columns_per_row")

    # Keep each RGBA image decodable by stock Qt, even if the build host allows more.
    qt_limit = QImageReader.allocationLimit() or _QT_DEFAULT_ALLOCATION_MIB
    qt_pixels = min(qt_limit, _QT_DEFAULT_ALLOCATION_MIB) * 1024 * 1024 // 4
    row_limit = min(
        spec.atlas.max_rows_per_atlas,
        _MAX_ATLAS_DIMENSION // ch,
        min(_MAX_ATLAS_PIXELS, qt_pixels) // (sheet_w * ch),
    )
    if row_limit < 1:
        raise ValueError("one atlas row exceeds the WebP height or Qt decode limit")

    # Keep all frames of each direct action together; aliases reuse the same placement.
    atlas_key = "main"
    atlas_rows = {atlas_key: 0}
    owners: dict[str, tuple[str, int, int]] = {}  # action -> (atlas, row, frames)
    atlas_aliases: dict[str, str] = {}
    for act in spec.actions:
        source_action = act.mirror_of or (None if act.flip_horizontal else act.copy_from)
        if source_action is not None:
            atlas_aliases[act.name] = source_action
            continue
        n = len(aligned_actions[act.name].frames)
        rows = math.ceil(n / cols)
        if not rows:
            raise ValueError(f"action {act.name} has no aligned frames")
        if rows > row_limit:
            raise ValueError(
                f"action {act.name} needs {rows} rows but an atlas fits {row_limit}; "
                "adjust the atlas layout to keep the action together"
            )
        start_row = atlas_rows[atlas_key]
        if start_row + rows > row_limit:
            if len(atlas_rows) == _MAX_ATLASES:
                raise ValueError(f"pack needs more than {_MAX_ATLASES} atlases; adjust the atlas layout")
            atlas_key = f"main{len(atlas_rows) + 1}"
            start_row = 0
        owners[act.name] = (atlas_key, start_row, n)
        atlas_rows[atlas_key] = start_row + rows

    if not owners:
        raise ValueError("pack must contain a direct action")
    total_decoded_pixels = sheet_w * ch * sum(atlas_rows.values())
    if total_decoded_pixels > _MAX_DECODED_PIXELS:
        raise ValueError(f"atlases may contain at most {_MAX_DECODED_PIXELS:,} decoded pixels")

    placements = owners.copy()
    for action_id in atlas_aliases:
        source_id = _resolve_alias(action_id, atlas_aliases)
        if source_id not in owners:
            raise ValueError(f"{action_id} does not resolve to an atlas source: {source_id}")
        placements[action_id] = owners[source_id]

    overlay_actions = {act.name for act in spec.actions if spec.is_overlay_action(act)}
    icon_atlas, icon_row, _ = "main", 0, 0
    if next(iter(owners)) in overlay_actions:
        default_form = forms_json.get(spec.default_form, {}) if isinstance(forms_json, dict) else {}
        idle_action = default_form.get("idleAction") if isinstance(default_form, dict) else None
        if isinstance(idle_action, str) and idle_action in placements:
            icon_atlas, icon_row, _ = placements[idle_action]

    pack_dir = spec.output_dir / spec.pet_id
    qa_dir = spec.output_dir / "qa"
    pack_dir.mkdir(parents=True, exist_ok=True)
    qa_dir.mkdir(parents=True, exist_ok=True)

    atlases_json: dict[str, Any] = {}
    for number, (key, rows) in enumerate(atlas_rows.items(), start=1):
        filename = "spritesheet.webp" if number == 1 else f"spritesheet_{number}.webp"
        atlases_json[key] = {"path": filename, "cellWidth": cw, "cellHeight": ch}
        _write_atlas(
            pack_dir / filename, (sheet_w, rows * ch), spec, key, owners, aligned_actions,
        )

    # Extract tempo-synced WAV audio for actions that enable audio
    audio_files: dict[str, str] = {}
    audio_timings: dict[str, list[int]] = {}
    for act in spec.actions:
        if not act.audio or act.video is None or act.name not in aligned_actions:
            continue
        durs = _durations_for(act, len(aligned_actions[act.name].frames))
        target_sec = sum(durs) / 1000.0
        audio_name = f"audio_{act.name}.wav"
        ok = extract_synced_audio(
            act.video,
            pack_dir / audio_name,
            target_duration_sec=target_sec,
            trim_start_sec=act.trim_start_sec,
            trim_end_sec=act.trim_end_sec,
        )
        if ok:
            audio_files[act.name] = audio_name
            audio_timings[act.name] = durs

    actions_json: dict[str, Any] = {}
    for act in spec.actions:
        key, start_row, n = placements[act.name]
        entry = {
            "label": act.label,
            "role": act.role,
            "frameCount": n,
            "layers": [
                {
                    "atlas": key,
                    "row": start_row,
                    "startColumn": 0,
                    "anchorX": cw // 2,
                    "anchorY": ch - spec.align.bottom_margin_px,
                    "hitTest": True,
                }
            ],
            "showInMenu": act.show_in_menu,
        }
        if act.direction:
            entry["direction"] = act.direction
        if act.mirror_of:
            entry["mirrorOf"] = act.mirror_of
        if act.include_in_showcase is not None:
            entry["includeInShowcase"] = act.include_in_showcase
        if act.frame_durations is not None:
            entry["frameDurations"] = list(act.frame_durations)
        else:
            entry["frameMs"] = act.frame_ms or 120
        if act.loop is not None:
            entry["loop"] = act.loop
        elif act.role in ("idle", "move"):
            entry["loop"] = True
        if act.repeat_count is not None:
            entry["repeatCount"] = act.repeat_count
        if act.hold_ms is not None:
            entry["holdMs"] = act.hold_ms
        if act.min_distance is not None:
            entry["minDistance"] = int(act.min_distance)
        if act.travel_start_frame is not None:
            entry["travelStartFrame"] = int(act.travel_start_frame)
        if act.travel_end_frame is not None:
            entry["travelEndFrame"] = int(act.travel_end_frame)
        if act.travel_distance_ratio is not None:
            entry["travelDistanceRatio"] = float(act.travel_distance_ratio)
        if act.max_vertical_ratio is not None:
            entry["maxVerticalRatio"] = float(act.max_vertical_ratio)
        if act.autoplay_weight is not None:
            entry["autoplayWeight"] = act.autoplay_weight
        if act.cooldown_ms is not None:
            entry["cooldownMs"] = act.cooldown_ms
        if act.autoplay_group is not None:
            entry["autoplayGroup"] = act.autoplay_group
        if act.takeoff_action is not None:
            entry["takeoffAction"] = act.takeoff_action
        if act.land_action is not None:
            entry["landAction"] = act.land_action
        sound_action = act.name
        if act.audio and act.video is None and act.mirror_of in audio_files:
            sound_action = act.mirror_of
            if _durations_for(act, n) != audio_timings[sound_action]:
                raise ValueError(f"{act.name}: mirrored audio requires the source frame timings")
        if sound_action in audio_files:
            entry["audio"] = audio_files[sound_action]
            entry["audioVolume"] = round(float(act.audio_volume), 3)
            entry["audioLoop"] = bool(act.audio_loop)
        actions_json[act.name] = entry

    manifest: dict[str, Any] = {
        "id": spec.pet_id,
        "displayName": spec.display_name,
        "description": spec.description,
        "spriteVersionNumber": 4,
        "defaultForm": spec.default_form,
        "iconFrame": {"atlas": icon_atlas, "row": icon_row, "column": 0},
        "atlases": atlases_json,
        "actions": actions_json,
        "forms": forms_json,
    }
    if spec.atlas.pixel_ratio != 1.0:
        manifest["pixelRatio"] = spec.atlas.pixel_ratio
    if spec.form_transition_effect is not None:
        manifest["formTransitionEffect"] = {
            "action": spec.form_transition_effect.action,
            "swapFrame": spec.form_transition_effect.swap_frame,
        }
    if spec.form_rotation is not None:
        manifest["formRotation"] = {"mode": spec.form_rotation}
    if spec.burst_footprint_width is not None:
        manifest["burstFootprintWidth"] = spec.burst_footprint_width
    if spec.gaze_anchor_ratio is not None:
        manifest["gazeAnchorRatio"] = spec.gaze_anchor_ratio
    if spec.digit_shortcuts is not None:
        manifest["digitShortcuts"] = spec.digit_shortcuts
    if spec.transformations:
        manifest["transformations"] = spec.transformations
    if spec.sequences:
        manifest["sequences"] = spec.sequences
    if spec.cooldown_groups:
        manifest["cooldownGroups"] = spec.cooldown_groups
    schema_path = REPO_ROOT / "schemas" / "pet-pack.schema.json"

    manifest_path = pack_dir / "pet.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # Validate JSON Schema
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    schema_errors: list[str] = []
    try:
        jsonschema.validate(instance=manifest, schema=schema)
    except jsonschema.ValidationError as exc:
        schema_errors.append(str(exc.message))

    atlas_paths = {key: pack_dir / atlas["path"] for key, atlas in atlases_json.items()}
    total_atlas_bytes = sum(path.stat().st_size for path in atlas_paths.values())
    capacity_errors = []
    if total_atlas_bytes > _MAX_ATLAS_BYTES:
        capacity_errors.append(f"encoded atlas files may total at most {_MAX_ATLAS_BYTES // (1024 * 1024)} MiB")
    if manifest_path.stat().st_size > _MAX_MANIFEST_BYTES:
        capacity_errors.append("pet.json is too large (maximum 256 KiB)")

    manifest_ok = False
    manifest_errors: list[str] = []
    overlay_only = None
    if not (schema_errors or capacity_errors):
        try:
            manifest_path, saved_manifest = _read_manifest(pack_dir)
            definition = _load_manifest(saved_manifest, manifest_path, is_bundled=False)
        except (ValueError, OSError) as exc:
            manifest_errors.append(str(exc))
        else:
            manifest_ok = True
            overlay_only = _overlay_only_action(definition)

    # An ordinary use of an action or any alias sharing its cells still requires visible bodies.
    body_placements = sorted({
        placement for name, placement in placements.items() if name != overlay_only
    })
    atlas_reports = {}
    for key, rows in atlas_rows.items():
        body_locations = tuple((row, n) for atlas, row, n in body_placements if atlas == key)
        atlas_reports[key] = _verify_atlas(
            atlas_paths[key], (sheet_w, rows * ch), spec, key, body_locations,
        )
    primary_atlas = atlas_reports["main"]
    pil_ok = all(atlas["pillow_ok"] for atlas in atlas_reports.values())
    qt_check = {
        **primary_atlas["qt_webp"],
        "checked": all(atlas["qt_webp"]["checked"] for atlas in atlas_reports.values()),
        "ok": all(atlas["qt_webp"]["ok"] for atlas in atlas_reports.values()),
    }

    # Per-action QA gates & visual preview generation
    action_reports: dict[str, Any] = {}
    all_gates_pass = manifest_ok and pil_ok and qt_check["ok"]
    recipes = {act.name: act for act in spec.actions}
    recipe_aliases = {a.name: a.mirror_of or a.copy_from for a in spec.actions if a.mirror_of or a.copy_from}

    for act in spec.actions:
        if act.name not in aligned_actions:
            continue
        aligned = aligned_actions[act.name]
        m = aligned.metrics
        overlay = act.name in overlay_actions
        stabilized = act.stabilize_body_motion or aligned.stabilize_body_motion
        body_motion = None
        if not overlay and (act.allow_vertical_motion or act.role == "move" or stabilized):
            source = recipes[_resolve_alias(act.name, recipe_aliases)]
            effect_only = frozenset(
                index for index, regions in source.glow_only_regions.items() if (0, 0, 1, 1) in regions
            )
            body_motion = measure_body_motion(
                aligned.frames, loop=actions_json[act.name].get("loop", False), effect_only=effect_only,
            )
            if source.planted_foot_region is None and body_motion.upper_body_x and body_motion.lower_body_y:
                m = replace(m, max_anchor_x_drift_px=body_motion.upper_body_x.span_px,
                            max_footline_drift_px=body_motion.lower_body_y.span_px)
        corners_ok = _check_corners_transparent(aligned.frames)
        ground_drift_exempt = overlay or act.allow_vertical_motion or stabilized
        foot_ok = ground_drift_exempt or m.max_footline_drift_px <= spec.qa.max_footline_drift_px
        x_ok = ground_drift_exempt or m.max_anchor_x_drift_px <= spec.qa.max_anchor_x_drift_px
        stabilization_ok = not stabilized or (
            body_motion is not None
            and body_motion.upper_body_method == "upper_body_template"
            and body_motion.upper_body_x is not None and body_motion.upper_body_y is not None
            and body_motion.upper_body_x.span_px <= spec.qa.max_anchor_x_drift_px
            and body_motion.upper_body_y.span_px <= spec.qa.max_footline_drift_px
        )
        area_ok = overlay or m.area_cv <= spec.qa.max_area_cv
        clip_ok = m.edge_clipped_frames <= spec.qa.allow_edge_clipped_frames
        visible_ok = not overlay or any(frame.getchannel("A").getbbox() for frame in aligned.frames)
        act_pass = corners_ok and foot_ok and x_ok and area_ok and clip_ok and visible_ok and stabilization_ok
        if not act_pass:
            all_gates_pass = False

        metrics_str = (
            f"frames={len(aligned.frames)} foot_drift={m.max_footline_drift_px:.2f}px "
            f"x_drift={m.max_anchor_x_drift_px:.2f}px area_cv={m.area_cv:.3f} clipped={m.edge_clipped_frames}"
        )
        if body_motion is not None and body_motion.upper_body_x and body_motion.upper_body_y:
            metrics_str += (f" upper_X/Y={body_motion.upper_body_x.span_px:.1f}/"
                            f"{body_motion.upper_body_y.span_px:.1f}px ({body_motion.upper_body_method})")
        # Render contact sheets & animations for primary video actions (skip mirror/copy duplicates)
        if act.video is not None and not skip_previews:
            for bg_mode in ("checker", "light", "dark"):
                _render_contact_sheet(
                    act.name,
                    aligned.frames,
                    metrics_str,
                    bg_mode,
                    qa_dir / f"{act.name}_sheet_{bg_mode}.png",
                    cols=min(8, len(aligned.frames)),
                )
            durs = _durations_for(act, len(aligned.frames))
            _save_animated_previews(act.name, aligned.frames, durs, qa_dir, f"cell_{cw}x{ch}")
            _save_animated_previews(
                act.name,
                aligned.highres_frames,
                durs,
                qa_dir,
                f"highres_{spec.atlas.highres_preview_size[0]}x{spec.atlas.highres_preview_size[1]}",
            )

        action_reports[act.name] = {
            "pass": act_pass,
            "corners_transparent": corners_ok,
            "footline_ok": foot_ok,
            "anchor_x_ok": x_ok,
            "area_ok": area_ok,
            "clip_ok": clip_ok,
            "metrics": asdict(m),
        }
        if overlay:
            action_reports[act.name]["overlay_visible"] = visible_ok
        if body_motion is not None:
            action_reports[act.name]["body_motion"] = asdict(body_motion)
        if stabilized:
            action_reports[act.name]["stabilization_ok"] = stabilization_ok

    report = {
        "pet_id": spec.pet_id,
        "format_version": manifest["spriteVersionNumber"],
        "pack_dir": str(pack_dir),
        "spritesheet": primary_atlas["path"],
        "spritesheet_size": primary_atlas["size"],
        "spritesheet_bytes": primary_atlas["bytes"],
        "atlases": atlas_reports,
        "total_atlas_bytes": total_atlas_bytes,
        "total_decoded_pixels": total_decoded_pixels,
        "capacity_errors": capacity_errors,
        "schema_ok": len(schema_errors) == 0,
        "schema_errors": schema_errors,
        "manifest_ok": manifest_ok,
        "manifest_errors": manifest_errors,
        "pillow_ok": pil_ok,
        "qt_webp": qt_check,
        "all_gates_pass": all_gates_pass,
        "actions": action_reports,
    }
    (qa_dir / "qa_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report
