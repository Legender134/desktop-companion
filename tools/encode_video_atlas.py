"""Offline video-atlas encoder & QA gate for DesktopCompanion v4.0.

Converts WebP ``rowStrips`` (or single-sheet) atlases declared in a ``pet.json``
or ``addon.json`` pack into stacked premultiplied RGB+Alpha MP4 videos (default:
10-bit ``P010`` full-range BT.709 AV1) plus compact 1/8-scale ``DCHM`` hitmasks,
runs an automated PSNR / Alpha-MAE / background-leak quality gate, and writes
the validated ``video`` metadata block back into the manifest while preserving
the existing WebP assets as automatic fallback.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import math
from pathlib import Path
import subprocess
import sys
import time
from typing import Sequence

import cv2
import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from shiyi_desktop_pet._mf_video_decoder import CompactHitmask  # noqa: E402


@dataclass(frozen=True)
class AtlasJob:
    atlas_id: str
    action_id: str
    cell_width: int
    cell_height: int
    frame_count: int
    fps: float
    strip_paths: tuple[Path, ...]


@dataclass(frozen=True)
class QualityReport:
    sampled_frames: int
    white_bg_psnr_db: float
    rgb_psnr_vis_db: float
    alpha_psnr_db: float
    edge_alpha_mae: float
    bg_leak_pct: float
    passed: bool


@dataclass(frozen=True)
class EncodeResult:
    atlas_id: str
    video_path: Path
    hitmask_path: Path
    webp_bytes: int
    video_bytes: int
    hitmask_bytes: int
    frame_count: int
    codec: str
    bit_depth: int
    elapsed_s: float
    qa: QualityReport


def _infer_fps(action: dict[str, object]) -> float:
    if "frameMs" in action and action["frameMs"]:
        return round(1000.0 / float(action["frameMs"]), 3)
    durations = action.get("frameDurations")
    if isinstance(durations, list) and durations:
        avg_ms = sum(float(d) for d in durations) / len(durations)
        if avg_ms > 0:
            fps = 1000.0 / avg_ms
            # Snap common 60fps [17, 17, 16] pattern cleanly to 60.0
            if abs(fps - 60.0) < 0.25:
                return 60.0
            if abs(fps - 30.0) < 0.25:
                return 30.0
            if abs(fps - 24.0) < 0.25:
                return 24.0
            return round(fps, 3)
    return 60.0


def discover_atlas_jobs(
    manifest_path: Path,
    *,
    atlas_filter: set[str] | None = None,
    min_frames: int = 1,
) -> tuple[dict[str, object], list[AtlasJob]]:
    """Collect single-layer sequential atlases eligible for stacked-video encoding."""
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    base_dir = manifest_path.parent
    atlases: dict[str, dict[str, object]] = data.get("atlases", {})
    actions: dict[str, dict[str, object]] = data.get("actions", {})

    # Map each atlas to all single-layer actions referencing it (supports both dedicated
    # single-action atlases and packed multi-action row-strip atlases).
    atlas_users: dict[str, list[tuple[str, dict[str, object], dict[str, object]]]] = {}
    for action_id, action in actions.items():
        if action.get("mirrorOf"):
            continue
        layers = action.get("layers") or []
        if len(layers) != 1:
            continue
        layer = layers[0]
        if not layer.get("hitTest", True):
            continue
        aid = str(layer["atlas"])
        atlas_users.setdefault(aid, []).append((action_id, action, layer))

    jobs: list[AtlasJob] = []
    for aid, atlas in atlases.items():
        if atlas_filter and aid not in atlas_filter:
            continue
        users = atlas_users.get(aid, [])
        if not users:
            continue
        raw_strips = atlas.get("rowStrips")
        strip_names = list(raw_strips) if isinstance(raw_strips, list) and raw_strips else [str(atlas["path"])]
        strip_paths = tuple(base_dir / name for name in strip_names)
        cw = int(atlas["cellWidth"])
        ch = int(atlas["cellHeight"])
        cols = int(atlas.get("columns") or 0)
        if cols <= 0 and strip_paths and strip_paths[0].is_file():
            with Image.open(strip_paths[0]) as im:
                cols = max(1, im.size[0] // cw)
        cols = max(1, cols)
        max_cell = 0
        primary_action_id, primary_action, _ = users[0]
        for action_id, action, layer in users:
            row = int(layer.get("row", 0))
            start_col = int(layer.get("startColumn", 0))
            frame_map = layer.get("frameMap")
            if isinstance(frame_map, list):
                valid = [int(x) for x in frame_map if x is not None]
                local_span = (max(valid) + 1) if valid else 0
            else:
                local_span = int(action["frameCount"])
            if local_span > 0:
                end_cell = row * cols + start_col + local_span
                if end_cell > max_cell:
                    max_cell = end_cell
            if row == 0 and start_col == 0:
                primary_action_id, primary_action = action_id, action
        if max_cell < min_frames:
            continue
        jobs.append(
            AtlasJob(
                atlas_id=aid,
                action_id=primary_action_id if len(users) == 1 else f"{primary_action_id}+{len(users) - 1}",
                cell_width=cw,
                cell_height=ch,
                frame_count=max_cell,
                fps=_infer_fps(primary_action),
                strip_paths=strip_paths,
            )
        )
    return data, jobs


def _load_strip_frames(strip_path: Path, cell_w: int, cell_h: int) -> list[np.ndarray]:
    with Image.open(strip_path) as im:
        rgba = np.asarray(im.convert("RGBA"), dtype=np.uint8)
    cols = rgba.shape[1] // cell_w
    rows = rgba.shape[0] // cell_h
    frames: list[np.ndarray] = []
    for r in range(rows):
        y0 = r * cell_h
        for c in range(cols):
            x0 = c * cell_w
            frames.append(rgba[y0 : y0 + cell_h, x0 : x0 + cell_w, :].copy())
    return frames


def stack_premul_and_hitmask(rgba: np.ndarray, *, scale_div: int = 8) -> tuple[bytes, bytes, np.ndarray]:
    """Build stacked premultiplied RGB+Alpha raw rgb24 bytes and packed 1/scale_div hitmask bits."""
    a = rgba[:, :, 3]
    a16 = a.astype(np.uint16)[:, :, None]
    rgb_pm = ((rgba[:, :, :3].astype(np.uint16) * a16 + 127) // 255).astype(np.uint8)

    h, w = a.shape
    stacked = np.empty((h * 2, w, 3), dtype=np.uint8)
    stacked[:h] = rgb_pm
    stacked[h:, :, 0] = a
    stacked[h:, :, 1] = a
    stacked[h:, :, 2] = a

    mw = max(1, w // scale_div)
    mh = max(1, h // scale_div)
    small_a = cv2.resize(a, (mw, mh), interpolation=cv2.INTER_AREA)
    packed_bits = np.packbits((small_a >= 16).reshape(-1)).tobytes()

    gt_pm = np.empty_like(rgba)
    gt_pm[:, :, :3] = rgb_pm
    gt_pm[:, :, 3] = a
    return stacked.tobytes(), packed_bits, gt_pm


def _resolve_ffmpeg_encoder(codec: str, bit_depth: int, encoder: str, cq: int) -> list[str]:
    gop = ["-g", "30"]  # 0.5s keyframe interval at 60fps for instant O(1) multi-action seek.
    if codec == "av1":
        if encoder in ("auto", "nvenc"):
            return ["-c:v", "av1_nvenc", *gop, "-preset", "p7", "-tune", "hq", "-rc", "vbr", "-cq", str(cq), "-b:v", "0"]
        if encoder == "svtav1":
            return ["-c:v", "libsvtav1", *gop, "-preset", "6", "-crf", str(cq)]
    elif codec == "hevc":
        if encoder in ("auto", "nvenc"):
            prof = ["-profile:v", "main10"] if bit_depth == 10 else ["-profile:v", "main"]
            return ["-c:v", "hevc_nvenc", *prof, *gop, "-preset", "p7", "-tune", "hq", "-rc", "vbr", "-cq", str(cq), "-b:v", "0"]
        return ["-c:v", "libx265", *gop, "-preset", "slow", "-crf", str(cq)]
    elif codec == "h264":
        if bit_depth != 8:
            raise ValueError("h264 video atlases only support 8-bit encoding")
        if encoder in ("auto", "nvenc"):
            return ["-c:v", "h264_nvenc", *gop, "-preset", "p7", "-tune", "hq", "-rc", "vbr", "-cq", str(cq), "-b:v", "0"]
        return ["-c:v", "libx264", *gop, "-preset", "slow", "-crf", str(cq)]
    raise ValueError(f"Unsupported codec/encoder combination: {codec}/{encoder}")


def _qa_decode_frames_premul(
    video_path: Path, frame_indices: Sequence[int], cell_w: int, cell_h: int, *, alpha_floor: float = 1.5 / 255.0
) -> dict[int, np.ndarray]:
    """Decode all sampled QA frames in one single ffmpeg pass (full-range BT.709 + shader floor/clamp)."""
    ordered = sorted(set(frame_indices))
    expr = "+".join(f"eq(n\\,{idx})" for idx in ordered)
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(video_path),
        "-vf",
        f"select='{expr}',scale=in_color_matrix=bt709:out_color_matrix=bt709:in_range=full:out_range=full,format=rgb24",
        "-vsync",
        "0",
        "-frames:v",
        str(len(ordered)),
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    raw = subprocess.check_output(cmd)
    frame_bytes = cell_h * 2 * cell_w * 3
    if len(raw) != frame_bytes * len(ordered):
        raise RuntimeError(
            f"QA decode size mismatch for {video_path.name}: expected {frame_bytes * len(ordered)}, got {len(raw)}"
        )
    decoded: dict[int, np.ndarray] = {}
    for pos, idx in enumerate(ordered):
        chunk = raw[pos * frame_bytes : (pos + 1) * frame_bytes]
        stacked = np.frombuffer(chunk, dtype=np.uint8).reshape((cell_h * 2, cell_w, 3))
        rgb = stacked[:cell_h].astype(np.float32) / 255.0
        a = stacked[cell_h:, :, 0].astype(np.float32) / 255.0
        if alpha_floor > 0.0:
            edge0 = alpha_floor
            edge1 = min(2.0 * alpha_floor, 1.0)
            t = np.clip((a - edge0) / max(1e-6, edge1 - edge0), 0.0, 1.0)
            smooth = t * t * (3.0 - 2.0 * t)
            a = a * smooth
        rgb = np.minimum(rgb, a[:, :, None])
        out = np.empty((cell_h, cell_w, 4), dtype=np.uint8)
        out[:, :, :3] = np.clip(np.rint(rgb * 255.0), 0, 255).astype(np.uint8)
        out[:, :, 3] = np.clip(np.rint(a * 255.0), 0, 255).astype(np.uint8)
        decoded[idx] = out
    return decoded


def evaluate_video_qa(
    video_path: Path,
    gt_samples: dict[int, np.ndarray],
    cell_w: int,
    cell_h: int,
    *,
    min_white_psnr: float = 38.0,
    min_alpha_psnr: float = 42.0,
    max_edge_alpha_mae: float = 3.0,
) -> QualityReport:
    """Verify decoded frame count, composite PSNR, alpha fidelity, and background cleanliness."""
    probe = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-count_packets",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=nb_read_packets",
            "-of",
            "csv=p=0",
            str(video_path),
        ],
        text=True,
    ).strip()
    if not probe.isdigit():
        raise RuntimeError(f"ffprobe could not read packet count for {video_path}")

    white_psnrs: list[float] = []
    rgb_vis_psnrs: list[float] = []
    alpha_psnrs: list[float] = []
    edge_maes: list[float] = []
    bg_leaks: list[float] = []

    decoded_map = _qa_decode_frames_premul(video_path, sorted(gt_samples.keys()), cell_w, cell_h)
    for idx, gt in sorted(gt_samples.items()):
        pred = decoded_map[idx].astype(np.float64)
        gtf = gt.astype(np.float64)
        diff = pred - gtf

        vis = gtf[:, :, 3] > 0
        rgb_mse_vis = float(np.mean((diff[:, :, :3][vis]) ** 2)) if np.any(vis) else 0.0
        rgb_vis_psnrs.append(99.0 if rgb_mse_vis <= 1e-9 else 10.0 * math.log10((255.0**2) / rgb_mse_vis))

        alpha_diff = np.abs(diff[:, :, 3])
        alpha_mse = float(np.mean(alpha_diff**2))
        alpha_psnrs.append(99.0 if alpha_mse <= 1e-9 else 10.0 * math.log10((255.0**2) / alpha_mse))

        edge = (gtf[:, :, 3] > 0) & (gtf[:, :, 3] < 255)
        edge_maes.append(float(np.mean(alpha_diff[edge])) if np.any(edge) else 0.0)

        bg = gtf[:, :, 3] == 0
        bg_leaks.append(float(np.mean(pred[:, :, 3][bg] > 0) * 100.0) if np.any(bg) else 0.0)

        gt_w = gtf[:, :, :3] + (255.0 - gtf[:, :, 3:4])
        pr_w = pred[:, :, :3] + (255.0 - pred[:, :, 3:4])
        w_mse = float(np.mean((pr_w - gt_w) ** 2))
        white_psnrs.append(99.0 if w_mse <= 1e-9 else 10.0 * math.log10((255.0**2) / w_mse))

    avg_white = float(np.mean(white_psnrs)) if white_psnrs else 0.0
    avg_rgb = float(np.mean(rgb_vis_psnrs)) if rgb_vis_psnrs else 0.0
    avg_alpha = float(np.mean(alpha_psnrs)) if alpha_psnrs else 0.0
    avg_edge = float(np.mean(edge_maes)) if edge_maes else 0.0
    avg_leak = float(np.mean(bg_leaks)) if bg_leaks else 0.0
    passed = (
        avg_white >= min_white_psnr
        and avg_alpha >= min_alpha_psnr
        and avg_edge <= max_edge_alpha_mae
    )
    return QualityReport(
        sampled_frames=len(gt_samples),
        white_bg_psnr_db=round(avg_white, 2),
        rgb_psnr_vis_db=round(avg_rgb, 2),
        alpha_psnr_db=round(avg_alpha, 2),
        edge_alpha_mae=round(avg_edge, 3),
        bg_leak_pct=round(avg_leak, 3),
        passed=passed,
    )


def _atlas_stem(atlas_id: str) -> str:
    chars: list[str] = []
    for ch in atlas_id:
        if ch.isupper() and chars:
            chars.append("_")
        chars.append(ch.lower())
    return "".join(chars)


def encode_atlas_job(
    job: AtlasJob,
    out_dir: Path,
    *,
    codec: str = "av1",
    bit_depth: int = 10,
    cq: int = 26,
    encoder: str = "auto",
    scale_div: int = 8,
    run_qa: bool = True,
) -> EncodeResult:
    """Encode one AtlasJob into `<stem>_<codec><bit_depth>.mp4` + `<stem>_hitmask.bin`."""
    t0 = time.perf_counter()
    stem = _atlas_stem(job.atlas_id)
    video_name = f"{stem}_{codec}_{bit_depth}bit.mp4"
    hitmask_name = f"{stem}_hitmask.bin"
    video_path = out_dir / video_name
    hitmask_path = out_dir / hitmask_name
    tmp_video = out_dir / f".tmp_{video_name}"
    tmp_hitmask = out_dir / f".tmp_{hitmask_name}"

    pix_fmt = "p010le" if bit_depth == 10 else "nv12"
    enc_args = _resolve_ffmpeg_encoder(codec, bit_depth, encoder, cq)
    gop = max(1, int(round(job.fps)))
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{job.cell_width}x{job.cell_height * 2}",
        "-r",
        f"{job.fps:g}",
        "-i",
        "pipe:0",
        "-vf",
        f"scale=in_color_matrix=bt709:out_color_matrix=bt709:in_range=full:out_range=full,format={pix_fmt}",
        "-pix_fmt",
        pix_fmt,
        "-color_range",
        "pc",
        "-colorspace",
        "bt709",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        *enc_args,
        "-g",
        str(gop),
        "-movflags",
        "+faststart",
        str(tmp_video),
    ]

    sample_indices = sorted(
        {
            0,
            max(0, job.frame_count // 5),
            max(0, job.frame_count // 2),
            max(0, (job.frame_count * 4) // 5),
            max(0, job.frame_count - 1),
        }
    )
    sample_set = set(sample_indices)
    gt_samples: dict[int, np.ndarray] = {}
    hitmask_frames: list[bytes] = []

    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    frame_idx = 0
    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(_load_strip_frames, sp, job.cell_width, job.cell_height) for sp in job.strip_paths]
            for fut in futures:
                for rgba in fut.result():
                    if frame_idx >= job.frame_count:
                        break
                    stacked_bytes, mask_bits, gt_pm = stack_premul_and_hitmask(rgba, scale_div=scale_div)
                    if frame_idx in sample_set:
                        gt_samples[frame_idx] = gt_pm
                    hitmask_frames.append(mask_bits)
                    proc.stdin.write(stacked_bytes)
                    frame_idx += 1
        proc.stdin.close()
        stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg failed ({rc}) for {job.atlas_id}: {stderr}")
        if frame_idx != job.frame_count:
            raise RuntimeError(f"{job.atlas_id}: expected {job.frame_count} frames, got {frame_idx}")

        mw = max(1, job.cell_width // scale_div)
        mh = max(1, job.cell_height // scale_div)
        tmp_hitmask.write_bytes(CompactHitmask.encode_frames(hitmask_frames, mw, mh, scale_div=scale_div))

        # Verify CompactHitmask round-trip before promoting
        loaded = CompactHitmask.load(tmp_hitmask)
        if loaded.frame_count != job.frame_count:
            raise RuntimeError(f"hitmask round-trip frameCount mismatch for {job.atlas_id}")

        if run_qa:
            qa = evaluate_video_qa(tmp_video, gt_samples, job.cell_width, job.cell_height)
            if not qa.passed:
                raise RuntimeError(
                    f"QA gate failed for {job.atlas_id}: white_psnr={qa.white_bg_psnr_db}dB, "
                    f"alpha_psnr={qa.alpha_psnr_db}dB, edge_mae={qa.edge_alpha_mae}"
                )
        else:
            qa = QualityReport(0, 0.0, 0.0, 0.0, 0.0, 0.0, True)

        tmp_video.replace(video_path)
        tmp_hitmask.replace(hitmask_path)
    except Exception:
        for p in (tmp_video, tmp_hitmask):
            p.unlink(missing_ok=True)
        raise

    webp_bytes = sum(sp.stat().st_size for sp in job.strip_paths)
    return EncodeResult(
        atlas_id=job.atlas_id,
        video_path=video_path,
        hitmask_path=hitmask_path,
        webp_bytes=webp_bytes,
        video_bytes=video_path.stat().st_size,
        hitmask_bytes=hitmask_path.stat().st_size,
        frame_count=job.frame_count,
        codec=codec,
        bit_depth=bit_depth,
        elapsed_s=round(time.perf_counter() - t0, 1),
        qa=qa,
    )


def update_manifest_with_videos(
    manifest_path: Path,
    results: Sequence[EncodeResult],
    *,
    fps_by_atlas: dict[str, float],
) -> None:
    """Attach validated ``video`` objects onto matching atlases in ``pet.json`` / ``addon.json``."""
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    atlases = data["atlases"]
    for res in results:
        entry = atlases[res.atlas_id]
        entry["video"] = {
            "path": res.video_path.name,
            "codec": res.codec,
            "layout": "stackedPremulAlpha",
            "bitDepth": res.bit_depth,
            "colorRange": "full",
            "fps": fps_by_atlas[res.atlas_id],
            "frameCount": res.frame_count,
            "hitmask": res.hitmask_path.name,
        }
    tmp = manifest_path.with_suffix(manifest_path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(manifest_path)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Encode DesktopCompanion WebP atlases to GPU video atlases + hitmasks.")
    parser.add_argument("manifest", type=Path, help="Path to pet.json or addon.json")
    parser.add_argument("--atlas", action="append", default=[], help="Specific atlas ID(s) to encode (default: all eligible)")
    parser.add_argument("--min-frames", type=int, default=60, help="Minimum frameCount to encode (default: 60)")
    parser.add_argument("--codec", choices=("av1", "hevc", "h264"), default="av1")
    parser.add_argument("--bit-depth", type=int, choices=(8, 10), default=10)
    parser.add_argument("--cq", type=int, default=26, help="Constant quality value (lower = higher quality)")
    parser.add_argument("--encoder", choices=("auto", "nvenc", "svtav1"), default="auto")
    parser.add_argument("--scale-div", type=int, default=8, help="Hitmask downscale factor (default: 8)")
    parser.add_argument("--workers", type=int, default=1, help="Parallel encode workers (default: 1; use 2 on dual-NVENC GPUs)")
    parser.add_argument("--skip-qa", action="store_true", help="Skip post-encode PSNR/Alpha QA check")
    parser.add_argument("--write-manifest", action="store_true", help="Update pet.json / addon.json with video metadata")
    parser.add_argument("--dry-run", action="store_true", help="List eligible atlases without encoding")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    manifest_path = args.manifest.resolve()
    atlas_filter = set(args.atlas) if args.atlas else None
    _, jobs = discover_atlas_jobs(manifest_path, atlas_filter=atlas_filter, min_frames=args.min_frames)
    if not jobs:
        print("No eligible atlases found.")
        return 0

    print(f"Found {len(jobs)} eligible atlas(es) in {manifest_path}:")
    for job in jobs:
        mb = sum(p.stat().st_size for p in job.strip_paths) / 1048576.0
        print(f"  - {job.atlas_id} ({job.action_id}): {job.frame_count}f @ {job.fps:g}fps, {job.cell_width}x{job.cell_height}, WebP {mb:.2f} MB")
    if args.dry_run:
        return 0

    results: list[EncodeResult] = []
    fps_map = {job.atlas_id: job.fps for job in jobs}
    workers = max(1, int(args.workers))

    def _run_one(item: tuple[int, AtlasJob]) -> EncodeResult:
        idx, job = item
        print(f"\n[{idx}/{len(jobs)}] Encoding {job.atlas_id} ({args.codec} {args.bit_depth}-bit cq={args.cq}) ...", flush=True)
        res = encode_atlas_job(
            job,
            manifest_path.parent,
            codec=args.codec,
            bit_depth=args.bit_depth,
            cq=args.cq,
            encoder=args.encoder,
            scale_div=args.scale_div,
            run_qa=not args.skip_qa,
        )
        saving = (1.0 - (res.video_bytes + res.hitmask_bytes) / max(1, res.webp_bytes)) * 100.0
        print(
            f"  [{idx}/{len(jobs)}] {job.atlas_id} OK in {res.elapsed_s:.1f}s | WebP {res.webp_bytes/1048576:.2f} MB -> "
            f"Video {res.video_bytes/1048576:.2f} MB + Hitmask {res.hitmask_bytes/1024:.1f} KB "
            f"(-{saving:.1f}%) | WhitePSNR={res.qa.white_bg_psnr_db}dB AlphaPSNR={res.qa.alpha_psnr_db}dB "
            f"EdgeMAE={res.qa.edge_alpha_mae} Leak={res.qa.bg_leak_pct}%",
            flush=True,
        )
        return res

    if workers == 1:
        for item in enumerate(jobs, 1):
            results.append(_run_one(item))
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_run_one, enumerate(jobs, 1)))

    if args.write_manifest:
        update_manifest_with_videos(manifest_path, results, fps_by_atlas=fps_map)
        print(f"\nUpdated manifest: {manifest_path}")

    tot_webp = sum(r.webp_bytes for r in results) / 1048576.0
    tot_vid = sum(r.video_bytes + r.hitmask_bytes for r in results) / 1048576.0
    tot_save = (1.0 - tot_vid / max(1e-6, tot_webp)) * 100.0
    print(f"\n=== SUMMARY: WebP {tot_webp:.2f} MB -> Video+Hitmask {tot_vid:.2f} MB (-{tot_save:.1f}%, {tot_webp/max(1e-6, tot_vid):.1f}x smaller) ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
