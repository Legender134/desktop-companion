"""CLI entry point for the video-to-desktop-pet automated pipeline."""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable, Iterator
from pathlib import Path

from PIL import Image

from .align import AlignedAction, FrameAligner, align_overlay_action, feather_effect_edges, fit_end_pose
from .matting import matte_frame_paths_cached, recover_exterior_light_cached
from .pack_and_qa import REPO_ROOT, pack_and_verify
from .spec import EndPoseFit, PetSpec, load_spec
from .video_extract import extract_video_frames
from .workflow_helpers import (
    align_keyframe_to_base,
    pad_to_9x16_edge_clamp,
    scaffold_pet_run,
    stage_isolated_preview,
)


def _matte_images(
    paths: Iterable[Path], fx_edge_feather: tuple[float, float] | None = None,
    end_pose_fit: EndPoseFit | None = None,
    start_pose_fit: EndPoseFit | None = None,
) -> Iterator[Image.Image]:
    for index, path in enumerate(paths):
        with Image.open(path) as frame:
            matte = frame if fx_edge_feather is None else feather_effect_edges(frame, fx_edge_feather)
            if start_pose_fit is not None:
                # Run the same easing in reverse: the entry fit releases at settle_frame.
                reverse_index = start_pose_fit.start_frame + start_pose_fit.settle_frame - index
                matte = fit_end_pose(matte, reverse_index, start_pose_fit)
            yield matte if end_pose_fit is None else fit_end_pose(matte, index, end_pose_fit)


def build_pet(
    spec: PetSpec,
    *,
    only_action: str | None = None,
    force: bool = False,
    skip_previews: bool = False,
    max_extract_height: int | None = None,
) -> dict:
    # Step 1: Extract & matte all video-backed actions
    matted_by_action: dict[str, list[Path]] = {}
    for act in spec.actions:
        if only_action and act.name != only_action:
            continue
        if act.video is None:
            continue
        print(f"[extract] {act.name}: {act.video.name} -> {act.frame_count} frames")
        raw_frames = extract_video_frames(
            act.video,
            spec.cache_dir,
            act.name,
            frame_count=act.frame_count,
            trim_start_sec=act.trim_start_sec,
            trim_end_sec=act.trim_end_sec,
            loop_close=act.loop_close,
            sample_frames=act.sample_frames,
            force=force,
            max_height=max_extract_height,
        )
        matte_mode = act.overlay_alpha_mode or f"{spec.matting.model_name} + despill"
        print(f"[matte]   {act.name}: {len(raw_frames)} frames ({matte_mode})")
        matted_by_action[act.name] = matte_frame_paths_cached(
            raw_frames,
            spec.matting,
            spec.cache_dir,
            f"{spec.pet_id}_{act.name}",
            force=force,
            rescue_detached_fx=act.rescue_detached_fx,
            rescue_optical_fx=act.rescue_optical_fx,
            luminous_glow_clean=act.luminous_glow_clean,
            opaque_glow_regions=act.opaque_glow_regions,
            recover_luminous_trails=act.recover_luminous_trails,
            glow_only_regions=act.glow_only_regions,
            overlay_alpha_mode=act.overlay_alpha_mode,
        )
        if act.glow_subject_mask is not None:
            matted_by_action[act.name] = recover_exterior_light_cached(
                raw_frames, matted_by_action[act.name], act.glow_subject_mask,
                cache_dir=spec.cache_dir, corner_zero_px=spec.matting.corner_zero_px,
                effect_only_frames={
                    index for index, regions in act.glow_only_regions.items()
                    if (0, 0, 1, 1) in regions
                }, force=force,
            )
        del raw_frames

    aligned: dict[str, AlignedAction] = {}
    body_paths: dict[str, list[Path]] = {}
    for act in spec.actions:
        paths = matted_by_action.get(act.name)
        if paths is None:
            continue
        if spec.is_overlay_action(act):
            print(f"[align]   {act.name}: fitting the overlay plate to a fixed canvas")
            aligned[act.name] = align_overlay_action(
                _matte_images(paths, act.fx_edge_feather, act.end_pose_fit, act.start_pose_fit),
                act.cell_size or (spec.atlas.cell_width, spec.atlas.cell_height),
                spec.atlas.highres_preview_size,
            )
        else:
            body_paths[act.name] = paths

    # Keep FX plates outside the character reference, envelope and drift calculations.
    if body_paths:
        if spec.reference_image and spec.reference_image.is_file():
            print(f"[ref]     matting canonical master: {spec.reference_image.name}")
            with Image.open(spec.reference_image) as reference:
                ref_path = matte_frame_paths_cached(
                    [reference.convert("RGB")],
                    spec.matting,
                    spec.cache_dir,
                    f"{spec.pet_id}_canonical_master",
                    force=force,
                )[0]
        else:
            ref_path = body_paths.get("idle", next(iter(body_paths.values())))[0]

        fixed_camera = spec.align.mode == "fixed_camera"
        envelope_frames = (
            frame
            for act in spec.actions
            if act.cell_size is None and (fixed_camera or not act.allow_vertical_motion)
            for frame in _matte_images(body_paths.get(act.name, ()), act.fx_edge_feather, act.end_pose_fit, act.start_pose_fit)
        )
        with Image.open(ref_path) as reference:
            aligner = FrameAligner(
                reference,
                (spec.atlas.cell_width, spec.atlas.cell_height),
                spec.atlas.highres_preview_size,
                spec.align,
                envelope_frames=envelope_frames,
            )

        for act in spec.actions:
            if act.name in body_paths:
                stream = _matte_images(body_paths[act.name], act.fx_edge_feather, act.end_pose_fit, act.start_pose_fit)
                if act.cell_size is not None:
                    print(f"[align]   {act.name}: wide-canvas 1:1 anchor registration -> {act.cell_size[0]}x{act.cell_size[1]}")
                    aligned[act.name] = aligner.align_wide_action(
                        stream,
                        act.cell_size,
                        allow_vertical_motion=True,
                        stabilize_body_motion=act.stabilize_body_motion,
                        moving_body=act.role == "move",
                        anchor_bottom_pad_px=act.anchor_bottom_pad_px,
                    )
                else:
                    alignment = (
                        "stabilizing head and chest"
                        if act.stabilize_body_motion else "registering body to the cell"
                    )
                    print(f"[align]   {act.name}: {alignment}")
                    aligned[act.name] = aligner.align_action(
                        stream,
                        allow_vertical_motion=act.allow_vertical_motion,
                        planted_foot_region=act.planted_foot_region,
                        stabilize_body_motion=act.stabilize_body_motion,
                        moving_body=act.role == "move",
                    )

    for act in spec.actions:
        if act.warm_rgb_gain is not None and act.name in aligned:
            aligned[act.name] = aligned[act.name].with_warm_rgb_gain(
                act.warm_rgb_gain, act.warm_rgb_gain_end,
            )

    if only_action:
        m = aligned[only_action].metrics
        print(f"[done] single action '{only_action}': {m}")
        return {"only_action": only_action, "metrics": m}

    for act in spec.actions:
        if act.name in aligned:
            continue
        if act.copy_from:
            src = aligned[act.copy_from]
            aligned[act.name] = src.mirrored() if act.flip_horizontal else src
        elif act.mirror_of:
            aligned[act.name] = aligned[act.mirror_of].mirrored()

    # Step 4: Pack atlases and pet.json, then run automated QA and previews.
    print(f"[pack]    building pet pack -> {spec.output_dir / spec.pet_id}")
    report = pack_and_verify(spec, aligned, skip_previews=skip_previews)

    print("\n=== PET PIPELINE QA SUMMARY ===")
    print(f"Pet ID       : {report['pet_id']}")
    for key, atlas in report["atlases"].items():
        width, height = atlas["size"]
        print(f"Atlas {key}: {Path(atlas['path']).name} ({width}x{height}, {atlas['bytes'] / 1024:.1f} KiB)")
    print(f"Atlas total  : {report['total_decoded_pixels']:,} decoded pixels, {report['total_atlas_bytes'] / 1024:.1f} KiB")
    print(f"Schema OK    : {report['schema_ok']}  |  Runtime manifest OK: {report['manifest_ok']}"
          f"  |  Pillow OK: {report['pillow_ok']}  |  Qt WebP OK: {report['qt_webp'].get('ok')}")
    for error in report["schema_errors"]:
        print(f"Schema       : {error}")
    for error in report["manifest_errors"]:
        print(f"Manifest     : {error}")
    for error in report["capacity_errors"]:
        print(f"Capacity     : {error}")
    for name, a_rep in report["actions"].items():
        m = a_rep["metrics"]
        status = "PASS" if a_rep["pass"] else "FAIL"
        print(
            f"  [{status}] {name:12s} | foot_drift={m['max_footline_drift_px']:.2f}px "
            f"| x_drift={m['max_anchor_x_drift_px']:.2f}px | area_cv={m['area_cv']:.3f} "
            f"| clipped={m['edge_clipped_frames']}"
        )
    print(f"OVERALL GATE : {'PASS' if report['all_gates_pass'] else 'FAIL'}")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pet_pipeline", description="Video-to-DesktopCompanion automated pipeline")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Scaffold an isolated work/pet-runs/<id>/ workspace and starter pet_spec.yaml")
    p_init.add_argument("--id", required=True, help="Pet ID (matches package directory name, e.g. hanli)")
    p_init.add_argument("--name", required=True, help="Display name (e.g. 韩立)")
    p_init.add_argument("--run-dir", default=None, help="Run directory (defaults to work/pet-runs/<id>)")
    p_init.add_argument("--description", default="", help="Pet description")
    p_init.add_argument("--interaction-key", default="interact", help="Primary interaction action key")
    p_init.add_argument("--interaction-label", default="专属互动", help="Primary interaction menu label")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing pet_spec.yaml / state.json")

    p_pad = sub.add_parser("pad-9x16", help="Seamlessly edge-clamp a standing master to 1080x1920 for Google Flow")
    p_pad.add_argument("--input", required=True, help="Input standing master image")
    p_pad.add_argument("--output", required=True, help="Output 1080x1920 image path")
    p_pad.add_argument("--max-width", type=int, default=940, help="Max character width inside 1080px canvas")
    p_pad.add_argument("--max-height", type=int, default=1410, help="Max character height inside 1920px canvas")
    p_pad.add_argument("--stage-temp", action="store_true", help="Also copy to %TEMP% for chrome-devtools upload_file")

    p_ak = sub.add_parser("align-keyframe", help="Align an armed/alt-form Pose B keyframe to Pose A's exact footline & X-anchor (1080x1920)")
    p_ak.add_argument("--base", required=True, help="Base 1080x1920 Pose A master image")
    p_ak.add_argument("--target", required=True, help="Target Pose B keyframe image (e.g. holding weapon)")
    p_ak.add_argument("--output", required=True, help="Aligned 1080x1920 Pose B output path")
    p_ak.add_argument("--scale-override", type=float, default=None, help="Optional fixed scale multiplier")
    p_ak.add_argument("--stage-temp", action="store_true", help="Also copy to %TEMP% for chrome-devtools upload_file")

    p_build = sub.add_parser("build", help="Build and verify a pet pack from pet_spec.yaml")
    p_build.add_argument("--spec", required=True, help="Path to pet_spec.yaml")
    p_build.add_argument("--only-action", default=None, help="Process only one action")
    p_build.add_argument("--force", action="store_true", help="Bypass extract/matte cache")
    p_build.add_argument("--max-extract-height", type=int, metavar="PIXELS",
                         help="Downscale taller video frames before matting (e.g. 1440)")
    p_build.add_argument("--skip-previews", action="store_true",
                         help="Skip generating slow animated GIF/contact-sheet QA previews")

    p_prev = sub.add_parser("stage-preview", help="Stage clean preview_pets/, verify DesktopCompanion runtime, and generate .bat launcher")
    p_prev.add_argument("--spec", required=True, help="Path to pet_spec.yaml")

    args = parser.parse_args(argv)
    if args.command == "init":
        run_dir = Path(args.run_dir) if args.run_dir else (REPO_ROOT / "work" / "pet-runs" / args.id)
        spec_path = scaffold_pet_run(
            args.id,
            args.name,
            run_dir,
            description=args.description,
            interaction_key=args.interaction_key,
            interaction_label=args.interaction_label,
            force=args.force,
        )
        print(f"[init] scaffolded pet run -> {spec_path}")
        return 0

    if args.command == "pad-9x16":
        res = pad_to_9x16_edge_clamp(
            Path(args.input),
            Path(args.output),
            max_content_size=(args.max_width, args.max_height),
            stage_temp=args.stage_temp,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "align-keyframe":
        res = align_keyframe_to_base(
            Path(args.base),
            Path(args.target),
            Path(args.output),
            scale_override=args.scale_override,
            stage_temp=args.stage_temp,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "build":
        if args.max_extract_height is not None and args.max_extract_height < 1:
            p_build.error("--max-extract-height must be positive")
        spec = load_spec(args.spec)
        report = build_pet(spec, only_action=args.only_action, force=args.force,
                           skip_previews=args.skip_previews,
                           max_extract_height=args.max_extract_height)
        return 0 if report.get("all_gates_pass", True) else 2

    if args.command == "stage-preview":
        spec = load_spec(args.spec)
        summary = stage_isolated_preview(spec, repo_root=REPO_ROOT)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
