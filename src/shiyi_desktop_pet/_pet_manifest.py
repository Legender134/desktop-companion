"""Parse the standard layered pet pack and validate its cross-references."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import re
from sys import float_info
from types import MappingProxyType

from .hit_zones import HitZoneDefinition, parse_hit_zones
from .models import (
    ActionRole,
    AnimationSpec,
    PetActionDefinition,
    PetActionLayerDefinition,
    PetAtlasDefinition,
    PetAutoplayDefinition,
    PetCooldownGroupDefinition,
    PetDefinition,
    PetFormDefinition,
    PetFormTransitionEffect,
    PetSequenceDefinition,
    PetSequenceStep,
    PetStateActionChoice,
    PetTransformationDefinition,
    VideoAtlasDefinition,
)
from ._pet_pack_files import (
    _ACTION_KEY,
    _ATLAS_PATH,
    _MAX_ATLAS_BYTES,
    _MAX_ATLAS_DIMENSION,
    _MAX_ATLASES,
    _MAX_ROW_STRIPS,
    _PACK_KEY,
    _stat_regular_atlas_file,
    _is_int_between,
    _is_number_between,
    _parse_action_audio,
    _parse_manifest_identity,
)
from .music_pack import load_music_pack
from .persona import load_pack_persona
from .voice_pack import load_voice_pack


_MAX_ACTION_FRAMES = 2400
_VIDEO_ATLAS_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.mp4")
_VIDEO_HITMASK_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.(?:bin|hitmask)")


def _load_manifest(
    manifest: dict[str, object], manifest_path: Path, *, is_bundled: bool,
    stamps: dict[Path, tuple[int, int]] | None = None,
) -> PetDefinition:
    if not _is_int_between(manifest.get("spriteVersionNumber"), 4, 4):
        raise ValueError("unsupported sprite version; expected 4")
    directory = manifest_path.parent
    pet_id, display_name, description = _parse_manifest_identity(manifest, directory)
    allowed_fields = {
        "id",
        "displayName",
        "description",
        "spriteVersionNumber",
        "pixelRatio",
        "defaultForm",
        "formTransitionEffect",
        "formRotation",
        "burstFootprintWidth",
        "iconFrame",
        "gazeAnchorRatio",
        "digitShortcuts",
        "atlases",
        "cooldownGroups",
        "actions",
        "forms",
        "hitZones",
        "transformations",
        "sequences",
    }
    unknown = set(manifest) - allowed_fields
    if unknown:
        raise ValueError(
            f"v4 manifest contains unknown fields: {', '.join(sorted(unknown))}"
        )

    raw_atlases = manifest.get("atlases")
    first_atlas = next(iter(raw_atlases), "") if isinstance(raw_atlases, dict) else ""
    icon = manifest.get("iconFrame", {"atlas": first_atlas, "row": 0, "column": 0})
    if not isinstance(icon, dict) or set(icon) != {"atlas", "row", "column"}:
        raise ValueError("iconFrame must contain atlas, row, and column")
    icon_atlas, row, column = icon["atlas"], icon["row"], icon["column"]
    if not _is_int_between(row, 0, 2**31 - 1) or not _is_int_between(column, 0, 2**31 - 1):
        raise ValueError("iconFrame is outside the supported atlas grid")

    gaze_anchor = manifest.get("gazeAnchorRatio", {"x": 0.5, "y": 0.5})
    if not isinstance(gaze_anchor, dict) or set(gaze_anchor) != {"x", "y"}:
        raise ValueError("gazeAnchorRatio must contain x and y")
    gaze_x, gaze_y = gaze_anchor["x"], gaze_anchor["y"]
    if not _is_number_between(gaze_x, 0.0, 1.0) or not _is_number_between(
        gaze_y, 0.0, 1.0
    ):
        raise ValueError("gazeAnchorRatio values must be numbers from 0 to 1")

    atlases = _parse_atlases(raw_atlases, directory, stamps=stamps, icon=(icon_atlas, row))
    actions = _parse_actions(manifest.get("actions"), directory)
    effect = (
        _parse_transition_effect(manifest["formTransitionEffect"], actions)
        if "formTransitionEffect" in manifest else None
    )
    rotation = manifest.get("formRotation", {"mode": "hubDefault"})
    if not isinstance(rotation, dict) or set(rotation) != {"mode"} or rotation["mode"] not in (
        "hubDefault", "peerUniform"
    ):
        raise ValueError("formRotation.mode must be hubDefault or peerUniform")
    digit_shortcuts = _parse_digit_shortcuts(manifest.get("digitShortcuts", {}), actions)
    hit_zones = parse_hit_zones(manifest.get("hitZones", []), "hitZones")
    forms = _parse_forms(manifest.get("forms"))
    default_form = manifest.get("defaultForm")
    pixel_ratio = manifest.get("pixelRatio", 1.0)
    if "pixelRatio" in manifest and not _is_number_between(pixel_ratio, 1.0, 4.0):
        raise ValueError("pixelRatio must be a number from 1 to 4")
    footprint = manifest.get("burstFootprintWidth")
    if "burstFootprintWidth" in manifest and not _is_int_between(footprint, 1, 16384):
        raise ValueError("burstFootprintWidth must be an integer from 1 to 16384")
    transformations = _parse_transformations(manifest.get("transformations"))
    cooldown_groups = _parse_cooldown_groups(manifest.get("cooldownGroups"))
    sequences = _parse_sequences(manifest.get("sequences"), forms, actions, default_form)
    _validate_references(
        atlases,
        actions,
        forms,
        default_form,
        transformations,
        cooldown_groups,
        sequences,
        icon_atlas,
        effect,
        pixel_ratio=float(pixel_ratio),
    )
    definition = PetDefinition(
        pet_id=pet_id,
        display_name=display_name,
        description=description,
        manifest_path=manifest_path,
        is_bundled=is_bundled,
        icon_frame=(row, column),
        actions=actions,
        atlases=atlases,
        forms=forms,
        default_form=default_form,
        transformations=transformations,
        cooldown_groups=cooldown_groups,
        sequences=sequences,
        icon_atlas=icon_atlas,
        gaze_anchor_ratio=(float(gaze_x), float(gaze_y)),
        digit_shortcuts=digit_shortcuts,
        form_transition_effect=effect,
        form_rotation_mode=rotation["mode"],
        burst_footprint_width=footprint,
        pixel_ratio=float(pixel_ratio),
        hit_zones=hit_zones,
        persona=load_pack_persona(directory, {a.action_id for a in actions}),
    )
    voice_pack = load_voice_pack(directory, definition)
    music_pack = load_music_pack(directory, definition)
    if voice_pack is not None or music_pack is not None:
        definition = replace(definition, voice_pack=voice_pack, music_pack=music_pack)
    _validate_hit_zone_actions(definition)
    return definition


def _parse_transition_effect(
    value: object, actions: tuple[PetActionDefinition, ...]
) -> PetFormTransitionEffect:
    if not isinstance(value, dict) or set(value) != {"action", "swapFrame"}:
        raise ValueError("formTransitionEffect must contain action and swapFrame")
    action = next((item for item in actions if item.key == value["action"]), None)
    if action is None or action.spec is None:
        raise ValueError("formTransitionEffect.action must reference an authored action")
    if not _is_int_between(value["swapFrame"], 0, action.spec.frame_count - 1):
        raise ValueError("formTransitionEffect.swapFrame must be within the action's frameCount")
    return PetFormTransitionEffect(action.action_id, value["swapFrame"])


def _parse_digit_shortcuts(
    value: object, actions: tuple[PetActionDefinition, ...]
) -> tuple[tuple[int, str], ...]:
    if not isinstance(value, dict):
        raise ValueError("digitShortcuts must contain an object")
    action_ids = {
        action.action_id for action in actions if action.role is not ActionRole.GAZE
    }
    shortcuts: list[tuple[int, str]] = []
    for digit, action_id in value.items():
        if digit not in {"1", "2", "3", "4", "5", "6", "7", "8", "9"}:
            raise ValueError("digitShortcuts keys must be digits 1 through 9")
        if not isinstance(action_id, str) or action_id not in action_ids:
            raise ValueError(f"digitShortcuts.{digit} must name a playable action")
        shortcuts.append((int(digit), action_id))
    return tuple(shortcuts)


def _parse_video_atlas(value: object, directory: Path, label: str) -> VideoAtlasDefinition:
    if not isinstance(value, dict) or not {"path", "codec"} <= value.keys():
        raise ValueError(f"{label} must be an object containing path and codec")
    unknown = value.keys() - {
        "path", "codec", "layout", "bitDepth", "colorRange", "fps", "frameCount", "hitmask",
    }
    if unknown:
        raise ValueError(f"{label} contains unknown fields: {', '.join(sorted(unknown))}")

    path = value["path"]
    if not isinstance(path, str) or _VIDEO_ATLAS_PATH.fullmatch(path) is None:
        raise ValueError(f"{label}.path must be a bare .mp4 filename")
    codec = value["codec"]
    if codec not in ("av1", "hevc", "h264"):
        raise ValueError(f"{label}.codec must be av1, hevc, or h264")
    layout = value.get("layout", "stackedPremulAlpha")
    if layout != "stackedPremulAlpha":
        raise ValueError(f"{label}.layout must be stackedPremulAlpha")
    bit_depth = value.get("bitDepth", 8)
    if type(bit_depth) is not int or bit_depth not in (8, 10):
        raise ValueError(f"{label}.bitDepth must be 8 or 10")
    color_range = value.get("colorRange", "full")
    if color_range not in ("full", "limited"):
        raise ValueError(f"{label}.colorRange must be full or limited")
    fps = value.get("fps", 60.0)
    if not _is_number_between(fps, 0.0, float_info.max) or fps <= 0:
        raise ValueError(f"{label}.fps must be a positive finite number")
    frame_count = value.get("frameCount", 1)
    if not _is_int_between(frame_count, 1, 2**31 - 1):
        raise ValueError(f"{label}.frameCount must be a positive 32-bit integer")

    hitmask_path = None
    if "hitmask" in value:
        hitmask = value["hitmask"]
        if not isinstance(hitmask, str) or _VIDEO_HITMASK_PATH.fullmatch(hitmask) is None:
            raise ValueError(f"{label}.hitmask must be a bare .bin or .hitmask filename")
        hitmask_path = directory / hitmask

    return VideoAtlasDefinition(
        path=directory / path,
        codec=codec,
        layout=layout,
        bit_depth=bit_depth,
        color_range=color_range,
        fps=float(fps),
        frame_count=frame_count,
        hitmask_path=hitmask_path,
    )


def _parse_atlases(
    value: object, directory: Path, *, stamps: dict[Path, tuple[int, int]] | None = None,
    icon: tuple[str, int] | None = None,
) -> tuple[PetAtlasDefinition, ...]:
    if not isinstance(value, dict) or not 1 <= len(value) <= _MAX_ATLASES:
        raise ValueError(f"v4 atlases must contain 1 through {_MAX_ATLASES} named atlases")
    _validate_keys(value, "atlas")

    definitions: list[PetAtlasDefinition] = []
    paths: set[str] = set()
    encoded_bytes = 0
    for key, raw_entry in value.items():
        if not isinstance(raw_entry, dict):
            raise ValueError(
                f"atlases.{key} must contain path, cellWidth, and cellHeight"
            )
        entry_keys = set(raw_entry)
        required_keys = {"path", "cellWidth", "cellHeight"}
        if not required_keys.issubset(entry_keys) or not entry_keys.issubset(
            required_keys | {"rowStrips", "video"}
        ):
            raise ValueError(
                f"atlases.{key} must contain path, cellWidth, and cellHeight"
            )
        path_value = raw_entry["path"]
        if (
            not isinstance(path_value, str)
            or _ATLAS_PATH.fullmatch(path_value) is None
            or Path(path_value).name != path_value
        ):
            raise ValueError(f"atlases.{key}.path must be a bare WebP filename")
        if path_value in paths:
            raise ValueError("v4 atlases must use distinct files")
        cell_width = raw_entry["cellWidth"]
        cell_height = raw_entry["cellHeight"]
        if not _is_int_between(cell_width, 1, 2**31 - 1):
            raise ValueError(f"atlases.{key}.cellWidth must be a positive integer")
        if not _is_int_between(cell_height, 1, 2**31 - 1):
            raise ValueError(f"atlases.{key}.cellHeight must be a positive integer")

        path = directory / path_value
        size = _stat_regular_atlas_file(
            path,
            f"atlases.{key} atlas file is missing",
            f"atlases.{key} atlas file cannot be a link",
            stamps=stamps if icon and key == icon[0] else None,
        )
        if size <= 0:
            raise ValueError(f"atlases.{key} atlas file is empty")
        encoded_bytes += size
        if encoded_bytes > _MAX_ATLAS_BYTES:
            raise ValueError(
                f"v4 encoded atlas files may total at most {_MAX_ATLAS_BYTES // (1024 * 1024)} MiB"
            )
        paths.add(path_value)

        row_strips: list[Path] = []
        raw_strips = raw_entry.get("rowStrips")
        if raw_strips is not None:
            if not isinstance(raw_strips, list) or not 1 <= len(raw_strips) <= _MAX_ROW_STRIPS:
                raise ValueError(
                    f"atlases.{key}.rowStrips must list 1 through {_MAX_ROW_STRIPS} bare WebP filenames"
                )
            seen_in_atlas: set[str] = set()
            for idx, strip_name in enumerate(raw_strips):
                if (
                    not isinstance(strip_name, str)
                    or _ATLAS_PATH.fullmatch(strip_name) is None
                    or Path(strip_name).name != strip_name
                ):
                    raise ValueError(f"atlases.{key}.rowStrips[{idx}] must be a bare WebP filename")
                if strip_name in seen_in_atlas:
                    raise ValueError(f"atlases.{key}.rowStrips must use distinct files")
                seen_in_atlas.add(strip_name)
                if strip_name != path_value and strip_name in paths:
                    raise ValueError("v4 atlases must use distinct files")
                strip_path = directory / strip_name
                if strip_name == path_value:
                    strip_size = size
                else:
                    strip_size = _stat_regular_atlas_file(
                        strip_path,
                        f"atlases.{key} row strip file is missing: {strip_name}",
                        f"atlases.{key} row strip file cannot be a link",
                        stamps=stamps if icon == (key, idx) else None,
                    )
                    if strip_size <= 0:
                        raise ValueError(f"atlases.{key} row strip file is empty: {strip_name}")
                    encoded_bytes += strip_size
                    if encoded_bytes > _MAX_ATLAS_BYTES:
                        raise ValueError(
                            f"v4 encoded atlas files may total at most {_MAX_ATLAS_BYTES // (1024 * 1024)} MiB"
                        )
                    paths.add(strip_name)
                row_strips.append(strip_path)

        video = None
        if "video" in raw_entry:
            video_label = f"atlases.{key}.video"
            video = _parse_video_atlas(raw_entry["video"], directory, video_label)
            for field, file_path in (("path", video.path), ("hitmask", video.hitmask_path)):
                if file_path is None or file_path.name in paths:
                    continue
                label = f"{video_label}.{field}"
                file_size = _stat_regular_atlas_file(
                    file_path, f"{label} file is missing", f"{label} file cannot be a link"
                )
                if file_size <= 0:
                    raise ValueError(f"{label} file is empty")
                encoded_bytes += file_size
                if encoded_bytes > _MAX_ATLAS_BYTES:
                    raise ValueError(
                        f"v4 encoded atlas files may total at most {_MAX_ATLAS_BYTES // (1024 * 1024)} MiB"
                    )
                paths.add(file_path.name)

        definitions.append(
            PetAtlasDefinition(key, path, cell_width, cell_height, tuple(row_strips), video)
        )
    return tuple(definitions)


def _parse_actions(
    value: object,
    directory: Path | None = None,
) -> tuple[PetActionDefinition, ...]:
    if not isinstance(value, dict) or not 1 <= len(value) <= 128:
        raise ValueError("v4 actions must contain 1 through 128 named actions")
    _validate_keys(value, "action", pattern=_ACTION_KEY)
    definitions: list[PetActionDefinition] = []
    validated_audio: set[str] = set()
    allowed = {
        "label",
        "role",
        "direction",
        "showInMenu",
        "includeInShowcase",
        "speakingOnly",
        "autoplayWeight",
        "cooldownMs",
        "autoplayGroup",
        "minDistance",
        "travelDistanceRatio",
        "maxVerticalRatio",
        "mirrorOf",
        "frameCount",
        "frameMs",
        "frameDurations",
        "loop",
        "repeatCount",
        "holdMs",
        "travelStartFrame",
        "travelEndFrame",
        "takeoffAction",
        "landAction",
        "layers",
        "audio",
        "audioVolume",
        "audioLoop",
        "interactionRect",
    }
    for key, raw_entry in value.items():
        if not isinstance(raw_entry, dict):
            raise ValueError(f"actions.{key} must contain an object")
        unknown = set(raw_entry) - allowed
        if unknown:
            raise ValueError(
                f"actions.{key} contains unknown fields: {', '.join(sorted(unknown))}"
            )
        if not {"label", "role", "frameCount", "layers"} <= set(raw_entry):
            raise ValueError(f"actions.{key} is missing required v4 fields")

        label = _parse_label(raw_entry["label"], f"actions.{key}.label")
        try:
            role = ActionRole(raw_entry["role"])
        except (TypeError, ValueError) as error:
            raise ValueError(f"actions.{key}.role is unsupported") from error
        direction_value = raw_entry.get("direction")
        if role in {ActionRole.MOVE, ActionRole.BURST_MOVE}:
            if direction_value not in {"left", "right"}:
                raise ValueError(f"actions.{key}.direction must be left or right")
            direction = -1 if direction_value == "left" else 1
        else:
            if direction_value is not None:
                raise ValueError(
                    f"actions.{key}.direction is only valid for movement"
                )
            direction = 0
        for field in ("takeoffAction", "landAction"):
            if field not in raw_entry:
                continue
            if role is not ActionRole.MOVE:
                raise ValueError(f"actions.{key}.{field} requires role move")
            action_key = raw_entry[field]
            if not isinstance(action_key, str) or _ACTION_KEY.fullmatch(action_key) is None:
                raise ValueError(f"actions.{key}.{field} must be a safe action id")

        frame_count = raw_entry["frameCount"]
        if not _is_int_between(frame_count, 1, _MAX_ACTION_FRAMES):
            raise ValueError(f"actions.{key}.frameCount must be 1 through {_MAX_ACTION_FRAMES}")
        frame_ms = raw_entry.get("frameMs")
        durations_value = raw_entry.get("frameDurations")
        if (frame_ms is None) == (durations_value is None):
            raise ValueError(
                f"actions.{key} must contain exactly one of frameMs or frameDurations"
            )
        durations: tuple[int, ...] | None = None
        if frame_ms is not None:
            if not _is_int_between(frame_ms, 16, 2_000):
                raise ValueError(f"actions.{key}.frameMs must be 16 through 2000")
        else:
            if (
                not isinstance(durations_value, list)
                or len(durations_value) != frame_count
                or any(
                    not _is_int_between(item, 16, 2_000)
                    for item in durations_value
                )
            ):
                raise ValueError(
                    f"actions.{key}.frameDurations must match frameCount with values 16 through 2000"
                )
            durations = tuple(durations_value)
            frame_ms = durations[0]

        loop = raw_entry.get("loop", role is ActionRole.IDLE)
        if not isinstance(loop, bool):
            raise ValueError(f"actions.{key}.loop must be boolean")
        repeat_count = raw_entry.get("repeatCount", 1)
        if not _is_int_between(repeat_count, 1, 20):
            raise ValueError(f"actions.{key}.repeatCount must be 1 through 20")
        if loop and "repeatCount" in raw_entry:
            raise ValueError(f"actions.{key}.repeatCount cannot be used with loop")
        hold_ms = raw_entry.get("holdMs", 0)
        if not _is_int_between(hold_ms, 0, 10_000):
            raise ValueError(f"actions.{key}.holdMs must be 0 through 10000")
        if role is ActionRole.IDLE and not loop:
            raise ValueError(f"actions.{key} idle action must loop")
        if role in {ActionRole.INTERACTION, ActionRole.BURST_MOVE} and loop:
            raise ValueError(f"actions.{key} finite action cannot loop forever")
        if role is ActionRole.BURST_MOVE and repeat_count != 1:
            raise ValueError(f"actions.{key} burstMove repeatCount must be 1")
        if role is ActionRole.GAZE and frame_count not in {16, 32, 64}:
            raise ValueError(
                f"actions.{key} gaze action must contain 16, 32, or 64 frames"
            )

        weight = raw_entry.get("autoplayWeight", 10 if role is ActionRole.MOVE else 0)
        if not _is_int_between(weight, 0, 100):
            raise ValueError(f"actions.{key}.autoplayWeight must be 0 through 100")
        if role in {ActionRole.IDLE, ActionRole.GAZE} and weight:
            raise ValueError(f"actions.{key}.autoplayWeight must be 0 for its role")
        show = raw_entry.get("showInMenu", role is not ActionRole.GAZE)
        include = raw_entry.get("includeInShowcase", True)
        speaking_only = raw_entry.get("speakingOnly", False)
        if not isinstance(show, bool):
            raise ValueError(f"actions.{key}.showInMenu must be boolean")
        if not isinstance(include, bool):
            raise ValueError(f"actions.{key}.includeInShowcase must be boolean")
        if not isinstance(speaking_only, bool):
            raise ValueError(f"actions.{key}.speakingOnly must be boolean")
        cooldown = raw_entry.get("cooldownMs", 0)
        if not _is_int_between(cooldown, 0, 1_200_000):
            raise ValueError(f"actions.{key}.cooldownMs must be 0 through 1200000")
        autoplay_group = raw_entry.get("autoplayGroup", "")
        if not isinstance(autoplay_group, str) or (
            autoplay_group and _PACK_KEY.fullmatch(autoplay_group) is None
        ):
            raise ValueError(f"actions.{key}.autoplayGroup must be empty or a safe id")
        if role is not ActionRole.INTERACTION and autoplay_group:
            raise ValueError(
                f"actions.{key}.autoplayGroup is only valid for interaction actions"
            )
        min_distance = raw_entry.get("minDistance", 0)
        if not _is_int_between(min_distance, 0, 10_000):
            raise ValueError(f"actions.{key}.minDistance must be 0 through 10000")
        if role is not ActionRole.BURST_MOVE and min_distance:
            raise ValueError(f"actions.{key}.minDistance is only valid for burstMove")
        travel_ratio = raw_entry.get("travelDistanceRatio")
        vertical_ratio = raw_entry.get("maxVerticalRatio")
        if travel_ratio is not None and not _is_number_between(
            travel_ratio, 0.05, 1.0
        ):
            raise ValueError(
                f"actions.{key}.travelDistanceRatio must be 0.05 through 1"
            )
        if vertical_ratio is not None and not _is_number_between(
            vertical_ratio, 0.0, 1.0
        ):
            raise ValueError(f"actions.{key}.maxVerticalRatio must be 0 through 1")
        if role is not ActionRole.BURST_MOVE and (
            travel_ratio is not None or vertical_ratio is not None
        ):
            raise ValueError(f"actions.{key} travel ratios require burstMove")

        travel_start: int | None = None
        travel_end: int | None = None
        if role is ActionRole.BURST_MOVE:
            if frame_count < 3:
                raise ValueError(f"actions.{key} burstMove must contain at least 3 frames")
            travel_start = raw_entry.get("travelStartFrame", max(1, frame_count // 3))
            travel_end = raw_entry.get(
                "travelEndFrame",
                min(frame_count - 1, max(travel_start + 1, frame_count * 2 // 3))
                if isinstance(travel_start, int) and not isinstance(travel_start, bool)
                else None,
            )
            if not _is_int_between(travel_start, 0, frame_count - 2) or not _is_int_between(
                travel_end, travel_start + 1 if isinstance(travel_start, int) else 1, frame_count - 1
            ):
                raise ValueError(
                    f"actions.{key} travel frames must satisfy 0 <= start < end < frameCount"
                )
        elif "travelStartFrame" in raw_entry or "travelEndFrame" in raw_entry:
            raise ValueError(f"actions.{key} travel frames require burstMove")

        layers_value = raw_entry["layers"]
        if not isinstance(layers_value, list) or not 1 <= len(layers_value) <= 8:
            raise ValueError(f"actions.{key}.layers must contain 1 through 8 layers")
        layers: list[PetActionLayerDefinition] = []
        for index, layer_value in enumerate(layers_value):
            layers.append(
                _parse_layer(key, index, layer_value, frame_count)
            )
        if sum(layer.hit_test for layer in layers) != 1:
            raise ValueError(f"actions.{key} must contain exactly one hitTest layer")
        body = next(layer for layer in layers if layer.hit_test)
        interaction_rect = None
        if "interactionRect" in raw_entry:
            rect = raw_entry["interactionRect"]
            if (not isinstance(rect, list) or len(rect) != 4
                    or not all(_is_number_between(n, 0, _MAX_ATLAS_DIMENSION) for n in rect)
                    or rect[2] <= 0 or rect[3] <= 0):
                raise ValueError(f"actions.{key}.interactionRect must be [x, y, positive width, positive height]")
            interaction_rect = tuple(float(n) for n in rect)

        mirror_of = raw_entry.get("mirrorOf")
        if mirror_of is not None and (
            not isinstance(mirror_of, str) or _ACTION_KEY.fullmatch(mirror_of) is None
        ):
            raise ValueError(f"actions.{key}.mirrorOf must be a safe action id")
        audio_path, audio_volume, audio_loop = _parse_action_audio(
            key, raw_entry, directory, validated=validated_audio
        )
        definitions.append(
            PetActionDefinition(
                key,
                key,
                label,
                weight,
                spec=AnimationSpec(
                    body.row,
                    frame_count,
                    frame_ms,
                    None if loop else repeat_count,
                    hold_ms=hold_ms,
                    movement=direction if role is ActionRole.MOVE else 0,
                    start_column=body.start_column,
                    frame_durations=durations,
                ),
                role=role,
                direction=direction,
                show_in_menu=show,
                include_in_showcase=include,
                cooldown_ms=cooldown,
                autoplay_group=autoplay_group,
                min_distance=min_distance,
                travel_start_frame=travel_start,
                travel_end_frame=travel_end,
                travel_distance_ratio=float(travel_ratio) if travel_ratio is not None else None,
                max_vertical_ratio=float(vertical_ratio) if vertical_ratio is not None else None,
                mirror_of=mirror_of,
                layers=tuple(layers),
                audio_path=audio_path,
                audio_volume=audio_volume,
                audio_loop=audio_loop,
                takeoff_action=raw_entry.get("takeoffAction"),
                land_action=raw_entry.get("landAction"),
                speaking_only=speaking_only,
                interaction_rect=interaction_rect,
            )
        )
    finite_interactions = {
        action.key for action in definitions
        if action.role is ActionRole.INTERACTION and action.spec.loops is not None
    }
    return tuple(_resolve_flight_transitions(action, finite_interactions) for action in definitions)


def _resolve_flight_transitions(
    action: PetActionDefinition, finite_interactions: set[str]
) -> PetActionDefinition:
    """Resolve conventional flight clip names once, keeping each explicit reference."""
    if action.role is not ActionRole.MOVE or action.autoplay_weight == 0:
        return action
    side = "Right" if action.direction > 0 else "Left"
    if action.key == f"move{side}":
        takeoff, land = f"takeoff{side}", f"land{side}"
    elif action.key.endswith(f"Move{side}"):
        prefix = action.key.removesuffix(f"Move{side}")
        takeoff, land = f"{prefix}Takeoff{side}", f"{prefix}Land{side}"
    else:
        return action
    return replace(
        action,
        takeoff_action=action.takeoff_action or (takeoff if takeoff in finite_interactions else None),
        land_action=action.land_action or (land if land in finite_interactions else None),
    )


def _parse_layer(
    action_key: str, index: int, value: object, frame_count: int
) -> PetActionLayerDefinition:
    required = {"atlas", "row", "startColumn", "anchorX", "anchorY"}
    allowed = required | {
        "offsetX",
        "offsetY",
        "scalePercent",
        "opacityPercent",
        "hitTest",
        "optionalInSimplified",
        "frameMap",
    }
    prefix = f"actions.{action_key}.layers[{index}]"
    if not isinstance(value, dict) or not required <= set(value) or set(value) - allowed:
        raise ValueError(f"{prefix} does not match the documented layer fields")
    atlas_id = value["atlas"]
    if not isinstance(atlas_id, str) or _PACK_KEY.fullmatch(atlas_id) is None:
        raise ValueError(f"{prefix}.atlas must be a safe atlas id")
    for name in ("row", "startColumn", "anchorX", "anchorY"):
        if not _is_int_between(value[name], 0, 2**31 - 1):
            raise ValueError(f"{prefix}.{name} must be a non-negative integer")
    offset_x = value.get("offsetX", 0)
    offset_y = value.get("offsetY", 0)
    if not _is_int_between(offset_x, -100_000, 100_000) or not _is_int_between(
        offset_y, -100_000, 100_000
    ):
        raise ValueError(f"{prefix} offsets must be -100000 through 100000")
    scale = value.get("scalePercent", 100)
    opacity = value.get("opacityPercent", 100)
    if not _is_int_between(scale, 1, 1_000):
        raise ValueError(f"{prefix}.scalePercent must be 1 through 1000")
    if not _is_int_between(opacity, 0, 100):
        raise ValueError(f"{prefix}.opacityPercent must be 0 through 100")
    hit_test = value.get("hitTest", False)
    optional = value.get("optionalInSimplified", False)
    if not isinstance(hit_test, bool) or not isinstance(optional, bool):
        raise ValueError(f"{prefix} layer flags must be boolean")
    frame_map_value = value.get("frameMap")
    frame_map: tuple[int | None, ...] | None = None
    if frame_map_value is not None:
        if not isinstance(frame_map_value, list) or len(frame_map_value) != frame_count:
            raise ValueError(f"{prefix}.frameMap length must match frameCount")
        if any(
            item is not None
            and not _is_int_between(item, 0, _MAX_ACTION_FRAMES - 1)
            for item in frame_map_value
        ):
            raise ValueError(
                f"{prefix}.frameMap entries must be null or integers "
                f"from 0 through {_MAX_ACTION_FRAMES - 1}"
            )
        frame_map = tuple(frame_map_value)
    return PetActionLayerDefinition(
        atlas_id,
        value["row"],
        value["startColumn"],
        value["anchorX"],
        value["anchorY"],
        offset_x=offset_x,
        offset_y=offset_y,
        scale_percent=scale,
        opacity_percent=opacity,
        hit_test=hit_test,
        optional_in_simplified=optional,
        frame_map=frame_map,
    )


def _parse_forms(value: object) -> tuple[PetFormDefinition, ...]:
    if not isinstance(value, dict) or not 1 <= len(value) <= 16:
        raise ValueError("v4 forms must contain 1 through 16 named forms")
    _validate_keys(value, "form")
    definitions: list[PetFormDefinition] = []
    required = {
        "label",
        "idleAction",
        "representativeAction",
        "interactionActions",
    }
    movement_fields = {"moveRightAction", "moveLeftAction"}
    extra_movement_fields = ("extraMoveRightActions", "extraMoveLeftActions")
    burst_fields = {"burstRightAction", "burstLeftAction"}
    duration_fields = {"minDurationMs", "maxDurationMs"}
    allowed = required | movement_fields | set(extra_movement_fields) | burst_fields | duration_fields | {
        "gazeAction", "allowWander", "speakingAction", "hitZones",
    }
    for key, raw_entry in value.items():
        if (
            not isinstance(raw_entry, dict)
            or not required <= set(raw_entry)
            or set(raw_entry) - allowed
        ):
            raise ValueError(f"forms.{key} does not match the documented form fields")
        label = _parse_label(raw_entry["label"], f"forms.{key}.label")
        movement_keys = movement_fields.intersection(raw_entry)
        if movement_keys and movement_keys != movement_fields:
            raise ValueError(f"forms.{key} must provide both movement directions")
        extra_moves = []
        for field in extra_movement_fields:
            entries = raw_entry.get(field, [])
            if (
                not isinstance(entries, list)
                or any(not isinstance(item, str) or _ACTION_KEY.fullmatch(item) is None for item in entries)
                or len(set(entries)) != len(entries)
            ):
                raise ValueError(f"forms.{key}.{field} must contain distinct safe action ids")
            if entries and not movement_keys:
                raise ValueError(f"forms.{key}.{field} requires both primary movement directions")
            extra_moves.append(tuple(entries))
        allow_wander = raw_entry.get("allowWander")
        if "allowWander" in raw_entry and not isinstance(allow_wander, bool):
            raise ValueError(f"forms.{key}.allowWander must be boolean")
        if allow_wander and not movement_keys:
            raise ValueError(f"forms.{key}.allowWander requires both movement directions")

        minimum = raw_entry.get("minDurationMs")
        maximum = raw_entry.get("maxDurationMs")
        if duration_fields.intersection(raw_entry):
            if not (_is_int_between(minimum, 0, 1_200_000) and _is_int_between(maximum, 0, 1_200_000)):
                raise ValueError(f"forms.{key} must provide minDurationMs and maxDurationMs from 0 through 1200000")
            if minimum > maximum:
                raise ValueError(f"forms.{key}.minDurationMs cannot exceed maxDurationMs")

        reference_names = {"idleAction", "representativeAction"} | movement_keys | burst_fields.intersection(raw_entry)
        reference_names.update(raw_entry.keys() & {"gazeAction", "speakingAction"})
        if any(
            not isinstance(raw_entry[name], str)
            or _ACTION_KEY.fullmatch(raw_entry[name]) is None
            for name in reference_names
        ):
            raise ValueError(f"forms.{key} action references must be safe ids")
        interactions = raw_entry["interactionActions"]
        if (
            not isinstance(interactions, list)
            or not 1 <= len(interactions) <= 128
            or any(
                not isinstance(item, str) or _ACTION_KEY.fullmatch(item) is None
                for item in interactions
            )
            or len(set(interactions)) != len(interactions)
        ):
            raise ValueError(
                f"forms.{key}.interactionActions must contain distinct safe action ids"
            )
        definitions.append(
            PetFormDefinition(
                key,
                label,
                raw_entry["idleAction"],
                raw_entry.get("moveRightAction"),
                raw_entry.get("moveLeftAction"),
                raw_entry.get("gazeAction"),
                raw_entry["representativeAction"],
                tuple(interactions),
                allow_wander,
                burst_right_action=raw_entry.get("burstRightAction"),
                burst_left_action=raw_entry.get("burstLeftAction"),
                min_duration_ms=minimum,
                max_duration_ms=maximum,
                speaking_action=raw_entry.get("speakingAction"),
                extra_move_right_actions=extra_moves[0],
                extra_move_left_actions=extra_moves[1],
                hit_zones=(
                    parse_hit_zones(raw_entry["hitZones"], f"forms.{key}.hitZones")
                    if "hitZones" in raw_entry else None
                ),
            )
        )
    return tuple(definitions)


def _parse_transformations(
    value: object,
) -> tuple[PetTransformationDefinition, ...]:
    if value is None:
        return ()
    if not isinstance(value, dict) or len(value) > 32:
        raise ValueError("v4 transformations may contain at most 32 entries")
    _validate_keys(value, "transformation")
    definitions: list[PetTransformationDefinition] = []
    required = {
        "label",
        "fromForm",
        "toForm",
        "enterAction",
        "residentActions",
        "exitAction",
        "minDurationMs",
        "maxDurationMs",
        "showInMenu",
    }
    ramp_fields = {"rampDurationMs", "exitChanceAfterMin", "exitChanceAfterRamp"}
    allowed = required | ramp_fields | {"autoplay", "avoidResidentRepeat"}
    for key, raw_entry in value.items():
        if (
            not isinstance(raw_entry, dict)
            or not required <= set(raw_entry)
            or set(raw_entry) - allowed
        ):
            raise ValueError(
                f"transformations.{key} does not match the documented fields"
            )
        label = _parse_label(
            raw_entry["label"], f"transformations.{key}.label"
        )
        for name, pattern in (
            ("fromForm", _PACK_KEY),
            ("toForm", _PACK_KEY),
            ("enterAction", _ACTION_KEY),
            ("exitAction", _ACTION_KEY),
        ):
            if not isinstance(raw_entry[name], str) or pattern.fullmatch(raw_entry[name]) is None:
                raise ValueError(f"transformations.{key}.{name} must be a safe id")
        residents = _parse_resident_actions(
            raw_entry["residentActions"], f"transformations.{key}.residentActions"
        )
        minimum = raw_entry["minDurationMs"]
        maximum = raw_entry["maxDurationMs"]
        if not _is_int_between(minimum, 0, 1_200_000) or not _is_int_between(
            maximum, 0, 1_200_000
        ):
            raise ValueError(
                f"transformations.{key} durations must be 0 through 1200000"
            )
        if minimum > maximum:
            raise ValueError(
                f"transformations.{key}.minDurationMs cannot exceed maxDurationMs"
            )
        ramp = raw_entry.get("rampDurationMs")
        chance_min = raw_entry.get("exitChanceAfterMin")
        chance_ramp = raw_entry.get("exitChanceAfterRamp")
        if ramp_fields.intersection(raw_entry):
            if not ramp_fields <= raw_entry.keys():
                raise ValueError(f"transformations.{key} must provide all three exit ramp fields")
            if not _is_int_between(ramp, 0, maximum - minimum):
                raise ValueError(
                    f"transformations.{key}.rampDurationMs cannot run past maxDurationMs"
                )
            if not _is_int_between(chance_min, 0, 100) or not _is_int_between(
                chance_ramp, chance_min, 100
            ):
                raise ValueError(
                    f"transformations.{key} exit chances must be non-decreasing percentages"
                )
        avoid_repeat = raw_entry.get("avoidResidentRepeat", False)
        if not isinstance(avoid_repeat, bool):
            raise ValueError(f"transformations.{key}.avoidResidentRepeat must be boolean")
        show = raw_entry["showInMenu"]
        if not isinstance(show, bool):
            raise ValueError(f"transformations.{key}.showInMenu must be boolean")
        autoplay = _parse_autoplay(
            raw_entry.get("autoplay"), f"transformations.{key}.autoplay"
        )
        definitions.append(
            PetTransformationDefinition(
                key,
                label,
                raw_entry["fromForm"],
                raw_entry["toForm"],
                raw_entry["enterAction"],
                residents,
                raw_entry["exitAction"],
                minimum,
                maximum,
                show,
                autoplay,
                ramp_duration_ms=ramp,
                exit_chance_after_min=chance_min,
                exit_chance_after_ramp=chance_ramp,
                avoid_resident_repeat=avoid_repeat,
            )
        )
    return tuple(definitions)


def _parse_cooldown_groups(
    value: object,
) -> tuple[PetCooldownGroupDefinition, ...]:
    if value is None:
        return ()
    if not isinstance(value, dict) or len(value) > 32:
        raise ValueError("v4 cooldownGroups may contain at most 32 entries")
    _validate_keys(value, "cooldown group")
    definitions: list[PetCooldownGroupDefinition] = []
    for key, raw_entry in value.items():
        if not isinstance(raw_entry, dict) or set(raw_entry) != {"cooldownMs"}:
            raise ValueError(f"cooldownGroups.{key} must contain cooldownMs")
        cooldown = raw_entry["cooldownMs"]
        if not _is_int_between(cooldown, 0, 1_200_000):
            raise ValueError(
                f"cooldownGroups.{key}.cooldownMs must be 0 through 1200000"
            )
        definitions.append(PetCooldownGroupDefinition(key, cooldown))
    return tuple(definitions)


def _form_motion_steps(
    form: PetFormDefinition, actions: dict[str, PetActionDefinition], motion: str, repeats: int,
) -> tuple[PetSequenceStep, ...]:
    right = motion.endswith("Right")
    if motion in ("burstRight", "burstLeft"):
        key = form.burst_right_action if right else form.burst_left_action
        if key is None:
            raise ValueError(f"currentFormAction {motion} has no binding in form {form.key}")
        return (PetSequenceStep(key, 1, 0, None, True),)
    key = form.move_right_action if right else form.move_left_action
    if key not in actions:
        raise ValueError(f"currentFormAction {motion} has no movement binding in form {form.key}")
    move = actions[key]
    phases = ((move.takeoff_action, 1), (key, repeats), (move.land_action, 1))
    steps = [PetSequenceStep(clip, count, 0, None, False) for clip, count in phases if clip]
    steps[-1] = replace(steps[-1], safe_stop_after=True)
    return tuple(steps)


def _parse_sequences(
    value: object, forms: tuple[PetFormDefinition, ...], actions: tuple[PetActionDefinition, ...],
    default_form: str,
) -> tuple[PetSequenceDefinition, ...]:
    if value is None:
        return ()
    if not isinstance(value, dict) or len(value) > 16:
        raise ValueError("v4 sequences may contain at most 16 entries")
    _validate_keys(value, "sequence")
    definitions: list[PetSequenceDefinition] = []
    action_map = {action.action_id: action for action in actions}
    for key, raw_entry in value.items():
        dynamic = isinstance(raw_entry, dict) and "currentFormAction" in raw_entry
        required = {"label", "showInMenu", "currentFormAction" if dynamic else "steps"}
        allowed = required | {"autoplay"} | ({"repeatCount"} if dynamic else set())
        if (
            not isinstance(raw_entry, dict)
            or not required <= set(raw_entry)
            or set(raw_entry) - allowed
        ):
            raise ValueError(f"sequences.{key} does not match the documented fields")
        label = _parse_label(
            raw_entry["label"], f"sequences.{key}.label"
        )
        show = raw_entry["showInMenu"]
        if not isinstance(show, bool):
            raise ValueError(f"sequences.{key}.showInMenu must be boolean")
        autoplay = _parse_autoplay(raw_entry.get("autoplay"), f"sequences.{key}.autoplay")
        if dynamic:
            motion = raw_entry["currentFormAction"]
            if motion not in ("moveRight", "moveLeft", "burstRight", "burstLeft"):
                raise ValueError(f"sequences.{key}.currentFormAction must name a directional move or burst")
            repeats = raw_entry.get("repeatCount", 1)
            limit = 1 if motion.startswith("burst") else 20
            if not _is_int_between(repeats, 1, limit):
                raise ValueError(f"sequences.{key}.repeatCount must be 1 through {limit}")
            by_form = {form.key: _form_motion_steps(form, action_map, motion, repeats) for form in forms}
            if not isinstance(default_form, str) or default_form not in by_form:
                raise ValueError("defaultForm must reference a declared form")
            definitions.append(PetSequenceDefinition(
                key, label, show, by_form[default_form], autoplay, motion, MappingProxyType(by_form)
            ))
            continue
        steps_value = raw_entry["steps"]
        if not isinstance(steps_value, list) or not 1 <= len(steps_value) <= 128:
            raise ValueError(f"sequences.{key}.steps must contain 1 through 128 steps")
        steps: list[PetSequenceStep] = []
        for index, step_value in enumerate(steps_value):
            required_step = {"action", "repeatCount", "holdMs", "safeStopAfter"}
            if (
                not isinstance(step_value, dict)
                or not required_step <= set(step_value)
                or set(step_value) - (required_step | {"formAfter"})
            ):
                raise ValueError(
                    f"sequences.{key}.steps[{index}] does not match the documented fields"
                )
            action_id = step_value["action"]
            form_after = step_value.get("formAfter")
            if not isinstance(action_id, str) or _ACTION_KEY.fullmatch(action_id) is None:
                raise ValueError(f"sequences.{key}.steps[{index}].action must be a safe id")
            if form_after is not None and (
                not isinstance(form_after, str)
                or _PACK_KEY.fullmatch(form_after) is None
            ):
                raise ValueError(
                    f"sequences.{key}.steps[{index}].formAfter must be a safe id"
                )
            repeat_count = step_value["repeatCount"]
            hold_ms = step_value["holdMs"]
            safe_stop = step_value["safeStopAfter"]
            if not _is_int_between(repeat_count, 1, 20):
                raise ValueError(
                    f"sequences.{key}.steps[{index}].repeatCount must be 1 through 20"
                )
            if not _is_int_between(hold_ms, 0, 10_000):
                raise ValueError(
                    f"sequences.{key}.steps[{index}].holdMs must be 0 through 10000"
                )
            if not isinstance(safe_stop, bool):
                raise ValueError(
                    f"sequences.{key}.steps[{index}].safeStopAfter must be boolean"
                )
            steps.append(
                PetSequenceStep(
                    action_id, repeat_count, hold_ms, form_after, safe_stop
                )
            )
        definitions.append(
            PetSequenceDefinition(key, label, show, tuple(steps), autoplay)
        )
    return tuple(definitions)


def _parse_resident_actions(
    value: object, prefix: str
) -> tuple[PetStateActionChoice, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= 128:
        raise ValueError(f"{prefix} must contain 1 through 128 choices")
    choices: list[PetStateActionChoice] = []
    seen: set[str] = set()
    for index, raw_choice in enumerate(value):
        if not isinstance(raw_choice, dict) or set(raw_choice) != {"action", "weight"}:
            raise ValueError(f"{prefix}[{index}] must contain action and weight")
        action_id = raw_choice["action"]
        weight = raw_choice["weight"]
        if not isinstance(action_id, str) or _ACTION_KEY.fullmatch(action_id) is None:
            raise ValueError(f"{prefix}[{index}].action must be a safe id")
        if action_id in seen:
            raise ValueError(f"{prefix} cannot repeat an action")
        if not _is_int_between(weight, 1, 100):
            raise ValueError(f"{prefix}[{index}].weight must be 1 through 100")
        seen.add(action_id)
        choices.append(PetStateActionChoice(action_id, weight))
    return tuple(choices)


def _parse_autoplay(
    value: object, prefix: str
) -> PetAutoplayDefinition | None:
    if value is None:
        return None
    required = {"bucket", "weight", "minDelayMs", "maxDelayMs", "cooldownGroups"}
    if not isinstance(value, dict) or set(value) != required:
        raise ValueError(f"{prefix} must contain the documented autoplay fields")
    bucket = value["bucket"]
    if not isinstance(bucket, str) or _PACK_KEY.fullmatch(bucket) is None:
        raise ValueError(f"{prefix}.bucket must be a safe id")
    weight = value["weight"]
    minimum = value["minDelayMs"]
    maximum = value["maxDelayMs"]
    if not _is_int_between(weight, 1, 100):
        raise ValueError(f"{prefix}.weight must be 1 through 100")
    if not _is_int_between(minimum, 0, 1_200_000) or not _is_int_between(
        maximum, 0, 1_200_000
    ):
        raise ValueError(f"{prefix} delays must be 0 through 1200000")
    if minimum > maximum:
        raise ValueError(f"{prefix}.minDelayMs cannot exceed maxDelayMs")
    groups = value["cooldownGroups"]
    if (
        not isinstance(groups, list)
        or len(groups) > 32
        or any(
            not isinstance(group, str) or _PACK_KEY.fullmatch(group) is None
            for group in groups
        )
        or len(set(groups)) != len(groups)
    ):
        raise ValueError(f"{prefix}.cooldownGroups must contain distinct safe ids")
    return PetAutoplayDefinition(bucket, weight, minimum, maximum, tuple(groups))


def _validate_references(
    atlases: tuple[PetAtlasDefinition, ...],
    actions: tuple[PetActionDefinition, ...],
    forms: tuple[PetFormDefinition, ...],
    default_form: object,
    transformations: tuple[PetTransformationDefinition, ...],
    cooldown_groups: tuple[PetCooldownGroupDefinition, ...],
    sequences: tuple[PetSequenceDefinition, ...],
    icon_atlas: object,
    effect: PetFormTransitionEffect | None,
    *,
    pixel_ratio: float = 1.0,
) -> None:
    atlas_map = {item.key: item for item in atlases}
    action_map = {str(item.action_id): item for item in actions}
    form_map = {item.key: item for item in forms}
    group_keys = {item.key for item in cooldown_groups}
    sequence_keys = {item.key for item in sequences}

    if not isinstance(default_form, str) or default_form not in form_map:
        raise ValueError("v4 manifest contains an unknown defaultForm")
    if not isinstance(icon_atlas, str) or icon_atlas not in atlas_map:
        raise ValueError("iconFrame references an unknown atlas")
    for action in actions:
        for layer in action.layers:
            if layer.atlas_id not in atlas_map:
                raise ValueError(
                    f"actions.{action.key}.layers references an unknown atlas"
                )
        if action.interaction_rect is not None:
            # The rect is authored on the unmirrored action canvas in logical pixels.
            bounds = []
            for layer in action.layers:
                atlas = atlas_map[layer.atlas_id]
                left = layer.offset_x - round(layer.anchor_x * layer.scale_percent / 100)
                top = layer.offset_y - round(layer.anchor_y * layer.scale_percent / 100)
                bounds.append((left, top, left + round(atlas.cell_width * layer.scale_percent / 100),
                               top + round(atlas.cell_height * layer.scale_percent / 100)))
            lefts, tops, rights, bottoms = zip(*bounds)
            ratio = action.pixel_ratio or pixel_ratio
            x, y, w, h = action.interaction_rect
            if (x + w) * ratio > max(rights) - min(lefts) or (y + h) * ratio > max(bottoms) - min(tops):
                raise ValueError(f"actions.{action.key}.interactionRect is outside the action canvas")
        if action.mirror_of is not None:
            source = action_map.get(str(action.mirror_of))
            if source is None:
                raise ValueError(f"actions.{action.key}.mirrorOf references an unknown action")
            if source.mirror_of is not None:
                raise ValueError(f"actions.{action.key}.mirrorOf must name a direct action")
            if source.role is not action.role or source.direction != -action.direction:
                raise ValueError(
                    f"actions.{action.key} must mirror the opposite direction of the same role"
                )
        for field, action_id in (
            ("takeoffAction", action.takeoff_action),
            ("landAction", action.land_action),
        ):
            if action_id is None:
                continue
            target = action_map.get(action_id)
            if target is None:
                raise ValueError(f"actions.{action.key}.{field} references an unknown action")
            if (
                target.role is not ActionRole.INTERACTION
                or target.spec is None
                or target.spec.loops is None
            ):
                raise ValueError(f"actions.{action.key}.{field} must reference a finite interaction")

    form_residents = {
        (transformation.to_form, choice.action_id)
        for transformation in transformations
        for choice in transformation.resident_actions
    }
    for form in forms:
        references = (
            form.idle_action,
            form.move_right_action,
            form.move_left_action,
            form.gaze_action,
            form.representative_action,
            *form.interaction_actions,
        )
        if any(reference not in action_map for reference in references if reference is not None):
            raise ValueError(f"forms.{form.key} references an unknown action")
        if form.speaking_action is not None:
            speaking = action_map.get(form.speaking_action)
            if (
                speaking is None or speaking.role is not ActionRole.INTERACTION
                or speaking.spec is None or speaking.spec.loops is None
            ):
                raise ValueError(f"forms.{form.key}.speakingAction must reference a finite interaction action")
        for field, primary, extras, direction in (
            ("extraMoveRightActions", form.move_right_action, form.extra_move_right_actions, 1),
            ("extraMoveLeftActions", form.move_left_action, form.extra_move_left_actions, -1),
        ):
            for key in extras:
                if key == primary:
                    raise ValueError(f"forms.{form.key}.{field} cannot repeat the primary move")
                move = action_map.get(key)
                if move is None:
                    raise ValueError(f"forms.{form.key}.{field} references an unknown action: {key}")
                if move.role is not ActionRole.MOVE or move.direction != direction:
                    raise ValueError(f"forms.{form.key}.{field} must reference a move in the matching direction: {key}")
        for field, key, direction in (
            ("burstRightAction", form.burst_right_action, 1),
            ("burstLeftAction", form.burst_left_action, -1),
        ):
            if key is not None:
                burst = action_map.get(key)
                if burst is None:
                    raise ValueError(f"forms.{form.key}.{field} references an unknown action")
                if burst.role is not ActionRole.BURST_MOVE or burst.direction != direction:
                    raise ValueError(f"forms.{form.key}.{field} must reference a burstMove in the matching direction")
        idle = action_map[form.idle_action]
        right = action_map.get(form.move_right_action)
        left = action_map.get(form.move_left_action)
        moves_valid = (
            right is not None
            and right.role is ActionRole.MOVE
            and right.direction == 1
            and left is not None
            and left.role is ActionRole.MOVE
            and left.direction == -1
        )
        if form.key == default_form:
            if idle.role is not ActionRole.IDLE or not moves_valid:
                raise ValueError("default form must define idle and both move directions")
        else:
            stationary = right is None and left is None
            uses_finite_resident = (
                stationary
                and idle.role is ActionRole.INTERACTION
                and idle.spec is not None
                and idle.spec.loops is not None
                and (form.key, form.idle_action) in form_residents
            )
            if not (moves_valid or stationary) or not (
                idle.role is ActionRole.IDLE or uses_finite_resident
            ):
                raise ValueError(
                    f"forms.{form.key} must define idle and valid paired movement "
                    "or explicitly use a stationary resident"
                )
        if any(
            action_map[str(action_id)].role is not ActionRole.INTERACTION
            for action_id in form.interaction_actions
        ):
            raise ValueError(f"forms.{form.key}.interactionActions must be interactions")
        if form.gaze_action is not None:
            if form.key != default_form:
                raise ValueError("only the default form may define gazeAction")
            if action_map[str(form.gaze_action)].role is not ActionRole.GAZE:
                raise ValueError(f"forms.{form.key}.gazeAction must name a gaze action")

    action_owners: dict[str, set[str]] = {}
    for transformation in transformations:
        if transformation.from_form not in form_map or transformation.to_form not in form_map:
            raise ValueError(f"transformations.{transformation.key} references an unknown form")
        if transformation.from_form == transformation.to_form != default_form:
            raise ValueError("a peer transformation must connect two different forms")
        action_ids = (
            transformation.enter_action,
            *(choice.action_id for choice in transformation.resident_actions),
            transformation.exit_action,
        )
        if any(str(action_id) not in action_map for action_id in action_ids):
            raise ValueError(
                f"transformations.{transformation.key} references an unknown action"
            )
        for action_id in action_ids:
            action_owners.setdefault(action_id, set()).add(transformation.key)
        if transformation.ramp_duration_ms is not None:
            _validate_progressive_transformation(transformation, action_ids, action_map)

    for transformation in transformations:
        if transformation.ramp_duration_ms is None:
            continue
        action_ids = (
            transformation.enter_action,
            *(choice.action_id for choice in transformation.resident_actions),
            transformation.exit_action,
        )
        if any(len(action_owners[action_id]) > 1 for action_id in action_ids):
            raise ValueError("progressive transformation actions cannot be shared by transformations")

    # Without a shared effect, the hub supplies a route for unconnected pairs.
    hub_neighbors = {
        endpoint for item in transformations if default_form in (item.from_form, item.to_form)
        for endpoint in (item.from_form, item.to_form)
    }
    missing_exits = form_map.keys() - {default_form} - hub_neighbors
    if effect is None and missing_exits:
        raise ValueError(
            "non-default forms must have a transformation exit: "
            + ", ".join(sorted(missing_exits))
        )

    for sequence in sequences:
        for step in sequence.steps:
            action_id = str(step.action_id)
            if action_id not in action_map:
                if action_id in sequence_keys:
                    raise ValueError("sequence steps may reference actions only")
                raise ValueError(f"sequences.{sequence.key} references an unknown action")
            if step.form_after is not None and step.form_after not in form_map:
                raise ValueError(f"sequences.{sequence.key} references an unknown form")

    bucket_specs: dict[str, tuple[int, int, tuple[str, ...]]] = {}
    autoplays = [
        item.autoplay
        for item in (*transformations, *sequences)
        if item.autoplay is not None
    ]
    for autoplay in autoplays:
        unknown_groups = set(autoplay.cooldown_groups) - group_keys
        if unknown_groups:
            raise ValueError(
                f"autoplay bucket {autoplay.bucket} references an unknown cooldown group"
            )
        signature = (
            autoplay.min_delay_ms,
            autoplay.max_delay_ms,
            autoplay.cooldown_groups,
        )
        existing = bucket_specs.setdefault(autoplay.bucket, signature)
        if existing != signature:
            raise ValueError("autoplay bucket definitions must match")


def _validate_hit_zone_actions(definition: PetDefinition) -> None:
    scoped_zones: list[tuple[str, tuple[HitZoneDefinition, ...], PetFormDefinition | None]] = [
        ("hitZones", definition.hit_zones, None),
        *((f"forms.{form.key}.hitZones", form.hit_zones, form) for form in definition.forms if form.hit_zones),
    ]
    if not any(zones for _, zones, _ in scoped_zones):
        return
    reserved = set(definition.speaking_action_ids)
    if definition.form_transition_effect is not None:
        reserved.add(definition.form_transition_effect.action)
    finite_interactions = {
        action.action_id
        for action in definition.actions
        if action.role is ActionRole.INTERACTION
        and action.spec is not None
        and action.spec.loops is not None
        and action.action_id not in reserved
    }
    owners = definition.collect_action_forms()
    for prefix, zones, form in scoped_zones:
        for zone in zones:
            for choice in zone.actions:
                if choice.action not in finite_interactions:
                    raise ValueError(
                        f"{prefix}.{zone.id} must reference a finite interaction action: {choice.action}"
                    )
                if form is not None and form.key not in owners.get(choice.action, ()):
                    raise ValueError(
                        f"{prefix}.{zone.id} action must belong to its form: {choice.action}"
                    )


def _validate_progressive_transformation(
    transformation: PetTransformationDefinition,
    action_ids: tuple[str, ...],
    actions: dict[str, PetActionDefinition],
) -> None:
    prefix = f"transformations.{transformation.key}"
    if len(set(action_ids)) != len(action_ids):
        raise ValueError(f"{prefix} enter, resident, and exit actions must be distinct")

    enter, *internal = (actions[action_id] for action_id in action_ids)
    if any(
        action.role is not ActionRole.INTERACTION
        or action.spec is None
        or action.spec.loops is None
        for action in (enter, *internal)
    ):
        raise ValueError(f"{prefix} enter, resident, and exit actions must be finite interactions")
    if any(action.show_in_menu or action.autoplay_weight for action in internal):
        raise ValueError(f"{prefix} resident and exit actions must be hidden with autoplayWeight 0")
    if not (transformation.show_in_menu or transformation.autoplay or enter.autoplay_weight):
        raise ValueError(f"{prefix} must be visible or eligible for autoplay")


def _validate_keys(
    value: dict[object, object], name: str, *, pattern=_PACK_KEY
) -> None:
    if any(not isinstance(key, str) or pattern.fullmatch(key) is None for key in value):
        raise ValueError(f"v4 {name} ids must be safe 1 through 64 character names")


def _parse_label(value: object, prefix: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{prefix} must be text")
    label = value.strip()
    if (
        not label
        or len(label) > 80
        or any(ord(character) < 32 or 127 <= ord(character) <= 159 for character in label)
    ):
        raise ValueError(f"{prefix} must be 1 through 80 printable characters")
    return label
