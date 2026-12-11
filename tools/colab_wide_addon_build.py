"""Google Colab L4/A100 3-Tier Wide-Canvas Addon Pack Builder for DesktopCompanion.

Builds the `nangongwan3d` wide-canvas spell addon pack (`addonId: "wide-spells"`)
across all 3 distribution tiers (`standard` 1280x720@24fps, `hd` 2560x1440@24fps,
`uhd` 2560x1440@60fps) from Flow 4K source videos in 3 serialized GPU/CPU phases:

  Phase 1: GIMM-VFI-R-P (FP16, ds_factor=0.5) 24->60fps interpolation per trimmed
           segment BEFORE splicing (zero cross-seam optical-flow artifacts).
  Phase 2: BiRefNet_HR-matting (FP16, native 1152x2048 portrait) on deduplicated
           FG frames across requested tiers.
  Phase 3: True straight-alpha transparent RGBA compositing (exact 1:1 base idle
           scale lock), streaming rowStrips WebP packing, synced 48kHz stereo WAV
           generation, dual-backdrop QA sheets + 1:1 face crops + seam strips +
           60fps VFI strips, manifest/schema validation, and distribution ZIPs.

Also supports `--dry-run-schema` to validate the generated `addon.json` contract
locally against `shiyi_desktop_pet.addon_pack.apply_addon_pack` without GPU/4K inputs.
"""

from __future__ import annotations

import argparse
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
import gc
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any
import zipfile

import cv2
import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import gaussian_filter1d

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shiyi_desktop_pet._pet_manifest import _load_manifest, _parse_actions, _parse_atlases
from shiyi_desktop_pet._pet_pack_files import (
    _MAX_AUDIO_BYTES,
    _MAX_ATLAS_DIMENSION,
    _MAX_ROW_STRIPS,
    _read_manifest,
)
from shiyi_desktop_pet.addon_pack import apply_addon_pack, read_addon_metadata

ADDON_PET_ID = "nangongwan3d"
ADDON_ID = "wide-spells"
ADDON_VERSION = "1.0.0"
ADDON_CATEGORY = "wide-spells"
ADDON_DISPLAY_NAME = "南宫婉 · 宽幅神通扩展包"
ADDON_DESCRIPTION = "含三形态 6 组 16:9 宽幅电影级神通动作，严格 1:1 锁定基础待机比例。"

BG_WORK_W, BG_WORK_H = 2560, 1440
FG_WORK_W, FG_WORK_H = 1152, 2048

# Exact 1:1 base idle scale lock (measured on installed nangongwan3d pet.json):
# standard (1280x720, pixelRatio 1.0): char_h=355, y_feet=666, cx=640, anchor=(640, 720)
# hd / uhd (2560x1440, pixelRatio 2.0): char_h=710, y_feet=1332, cx=1280, anchor=(1280, 1440)
UHD_CHAR_H = 710.0
UHD_Y_FEET = 1332.0
UHD_CX = 1280.0

TIER_CONFIGS: dict[str, dict[str, Any]] = {
    "standard": {
        "width": 1280,
        "height": 720,
        "pixel_ratio": 1.0,
        "fps": 24,
        "cols": 10,
        "webp_quality": 84,
        "alpha_quality": 100,
        "webp_method": 2,
    },
    "hd": {
        "width": 2560,
        "height": 1440,
        "pixel_ratio": 2.0,
        "fps": 24,
        "cols": 6,
        "webp_quality": 86,
        "alpha_quality": 100,
        "webp_method": 2,
    },
    "uhd": {
        "width": 2560,
        "height": 1440,
        "pixel_ratio": 2.0,
        "fps": 60,
        "cols": 6,
        "webp_quality": 82,
        "alpha_quality": 70,
        "webp_method": 2,
    },
}


@dataclass(frozen=True)
class WideActionRecipe:
    key: str
    slug: str
    atlas_key: str
    label: str
    form: str
    bg_clips: tuple[str, str, str]
    fg_clips: tuple[str, str, str]
    splice_mode: str  # "smooth_retime" | "static_trim"
    bg_slices: tuple[tuple[int, int], tuple[int, int], tuple[int, int]]
    fg_slices: tuple[tuple[int, int], tuple[int, int], tuple[int, int]]
    bg_ov_24: int
    fg_ov_24: int
    bg_mode: str  # "nebula_full_mix" | "eclipse_moon" | "standard_fx"
    rescue_fire_ring: bool = False
    fg_pad_pre_24: int = 0
    fg_pad_post_24: int = 0
    override_audio: str | None = None
    retime_params: dict[str, Any] | None = None
    cooldown_ms: int = 14000
    autoplay_weight: int = 8
    audio_volume: float = 0.9


ACTIONS: tuple[WideActionRecipe, ...] = (
    WideActionRecipe(
        key="reincarnationLight",
        slug="reincarnation_light",
        atlas_key="wideReincarnationLight",
        label="轮回神光",
        form="default",
        bg_clips=("bg_seg1_t1", "bg_seg2_t3", "bg_seg3_t1"),
        fg_clips=("fg_seg1_t2", "fg_seg2_t2", "fg_seg3_t2"),
        splice_mode="smooth_retime",
        bg_slices=((16, 216), (0, 137), (0, 132)),
        fg_slices=((6, 184), (0, 96), (0, 132)),
        bg_ov_24=2,
        fg_ov_24=2,
        bg_mode="nebula_full_mix",
        rescue_fire_ring=False,
        retime_params={
            "seg1_len_24": 148,
            "seg2_len_24": 108,
            "seg3_len_24": 132,
            "bg1_mid_rel": 129,  # 145 - 16
            "bg1_end_rel": 199,  # 215 - 16
            "fg1_mid_rel": 106,  # 112 - 6
            "fg1_end_rel": 177,  # 183 - 6
            "bg2_mid_rel": 88,
            "bg2_end_rel": 136,
            "fg2_end_rel": 95,
            "audio_xf_sec": 0.12,
        },
    ),
    WideActionRecipe(
        key="shatteredMoonDomain",
        slug="shattered_moon_domain",
        atlas_key="wideShatteredMoonDomain",
        label="紫晶碎星月域",
        form="default",
        bg_clips=("bg_seg1_t1", "bg_seg2_t3", "bg_seg3_t1"),
        fg_clips=("fg_seg1_t2", "fg_seg2_t3", "fg_seg3_t3"),
        splice_mode="static_trim",
        bg_slices=((38, 182), (14, 106), (20, 132)),
        fg_slices=((12, 144), (0, 88), (0, 124)),
        bg_ov_24=4,
        fg_ov_24=2,
        bg_mode="eclipse_moon",
        rescue_fire_ring=False,
    ),
    WideActionRecipe(
        key="ringInferno",
        slug="ring_inferno",
        atlas_key="wideRingInferno",
        label="朱雀环·真火化凤",
        form="vermilion",
        bg_clips=("bg_seg1_t2", "bg_seg2_t3", "bg_seg3_t2"),
        fg_clips=("fg_seg1_t1", "fg_seg2_t2", "fg_seg3_t2"),
        splice_mode="static_trim",
        bg_slices=((12, 114), (2, 123), (3, 138)),
        fg_slices=((0, 99), (6, 100), (1, 144)),
        bg_ov_24=2,
        fg_ov_24=2,
        bg_mode="standard_fx",
        rescue_fire_ring=True,
        fg_pad_pre_24=10,
        fg_pad_post_24=12,
    ),
    WideActionRecipe(
        key="cultivationLotus",
        slug="cultivation_lotus",
        atlas_key="wideCultivationLotus",
        label="素女轮回·紫霞盘坐",
        form="default",
        bg_clips=("bg_seg1_t3", "bg_seg2_t1", "bg_seg3_t1"),
        fg_clips=("fg_seg1_t3", "fg_seg2_t1", "fg_seg3_t1"),
        splice_mode="static_trim",
        bg_slices=((4, 88), (4, 112), (0, 128)),
        fg_slices=((0, 94), (8, 96), (6, 144)),
        bg_ov_24=2,
        fg_ov_24=2,
        bg_mode="standard_fx",
        rescue_fire_ring=False,
    ),
    WideActionRecipe(
        key="ringTwinPhoenix",
        slug="ring_twin_phoenix",
        atlas_key="wideRingTwinPhoenix",
        label="朱雀逐空·霞带双凤",
        form="vermilion",
        bg_clips=("bg_seg1_t2", "bg_seg2_t1", "bg_seg3_t3"),
        fg_clips=("fg_seg1_t3", "fg_seg2_t2", "fg_seg3_t3"),
        splice_mode="static_trim",
        bg_slices=((1, 122), (0, 121), (5, 138)),
        fg_slices=((0, 87), (0, 140), (0, 144)),
        bg_ov_24=2,
        fg_ov_24=2,
        bg_mode="standard_fx",
        rescue_fire_ring=True,
        fg_pad_pre_24=1,
        fg_pad_post_24=3,
    ),
    WideActionRecipe(
        key="luoyunRainFirefly",
        slug="luoyun_rain_firefly",
        atlas_key="wideLuoyunRainFirefly",
        label="落云青雨·伞映流萤",
        form="luoyun",
        bg_clips=("bg_seg1_t2", "bg_seg2_t3", "bg_seg3_t3"),
        fg_clips=("fg_seg1_t1", "fg_seg2_t2", "fg_seg3_t1"),
        splice_mode="static_trim",
        bg_slices=((4, 92), (8, 124), (0, 124)),
        fg_slices=((0, 118), (0, 128), (0, 82)),
        bg_ov_24=2,
        fg_ov_24=2,
        bg_mode="standard_fx",
        rescue_fire_ring=False,
        override_audio="audio_luoyun_rain_firefly_flowmusic_v2.wav",
    ),
)

ACTIONS_BY_KEY: dict[str, WideActionRecipe] = {a.key: a for a in ACTIONS}


def _fps_durations(frame_count: int, fps: int) -> list[int]:
    """Exact Bresenham millisecond durations summing to round(frame_count * 1000 / fps)."""
    return [
        round((i + 1) * 1000.0 / fps) - round(i * 1000.0 / fps)
        for i in range(frame_count)
    ]


def _run_cmd(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr}")


def _sha256_file(path: Path) -> str:
    h = sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_clip_4k(input_root: Path, slug: str, clip_name: str) -> Path:
    candidates = [
        input_root / slug / "plan_a" / "videos_4k" / f"{clip_name}_4k.mp4",
        input_root / slug / "plan_a" / "videos_4k" / f"{clip_name}_1080p.mp4",
        input_root / slug / "videos_4k" / f"{clip_name}_4k.mp4",
        input_root / slug / "videos_4k" / f"{clip_name}_1080p.mp4",
        input_root / slug / f"{clip_name}_4k.mp4",
        input_root / slug / f"{clip_name}_1080p.mp4",
    ]
    for p in candidates:
        if p.is_file():
            return p
    raise FileNotFoundError(f"Missing 4K/1080p clip {clip_name} for {slug}; checked {candidates}")


def _probe_video_dims(video_path: Path) -> tuple[int, int]:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=p=0", str(video_path),
        ],
        text=True,
    ).strip()
    w_s, h_s = out.split(",")[:2]
    return int(w_s), int(h_s)


def _resolve_override_audio(
    input_root: Path, override_dir: Path | None, slug: str, filename: str
) -> Path:
    candidates: list[Path] = []
    if override_dir is not None:
        candidates.append(override_dir / filename)
    candidates.extend([
        input_root / slug / "plan_a" / "preview_720p" / filename,
        input_root / slug / filename,
        input_root / filename,
    ])
    for p in candidates:
        if p.is_file():
            return p
    raise FileNotFoundError(f"Missing override audio {filename}; checked {candidates}")


def _extract_trimmed_segment(
    video_path: Path,
    out_dir: Path,
    start_f: int,
    end_f: int,
    target_w: int,
    target_h: int,
    ext: str,
    *,
    sr_model_holder: list | None = None,
    sr_weights_path: Path | None = None,
    enable_sr: bool = True,
) -> list[Path]:
    """Decode exact 24fps frame slice [start_f, end_f) from MP4 to target_w x target_h.

    If source resolution is below target_w x target_h (e.g. Flow free 1080p) and
    `enable_sr` is True, runs RealESRGAN_x2plus FP16 2x AI SR before Lanczos downscale.
    """
    expected = end_f - start_f
    src_w, src_h = _probe_video_dims(video_path)
    needs_sr = enable_sr and (src_w < target_w or src_h < target_h)
    marker = out_dir / "_done.json"
    if marker.is_file():
        try:
            meta = json.loads(marker.read_text(encoding="utf-8"))
            if (
                meta.get("start") == start_f
                and meta.get("end") == end_f
                and meta.get("w") == target_w
                and meta.get("h") == target_h
                and meta.get("count") == expected
                and meta.get("sr") == needs_sr
            ):
                paths = [out_dir / f"raw_{i:04d}.{ext}" for i in range(expected)]
                if all(p.is_file() for p in paths):
                    return paths
        except Exception:
            pass

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if not needs_sr:
        vf = (
            f"select='between(n\\,{start_f}\\,{end_f - 1})',setpts=N/FRAME_RATE/TB,"
            f"scale={target_w}:{target_h}:flags=lanczos"
        )
        pattern = str(out_dir / f"raw_%04d.{ext}")
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(video_path), "-vf", vf, "-vsync", "0", "-start_number", "0"]
        if ext == "jpg":
            cmd += ["-q:v", "2"]
        cmd.append(pattern)
        _run_cmd(cmd)
        paths = sorted(out_dir.glob(f"raw_*.{ext}"))
    else:
        # Phase 0.5: Decode native 1080p trimmed frames -> RealESRGAN_x2plus FP16 2x -> Lanczos target_w x target_h
        import torch
        from tools.colab_vfi60_build import _load_realesrgan_x2plus, _upscale_batch_realesrgan

        assert sr_model_holder is not None and sr_weights_path is not None
        if not sr_model_holder:
            print(f"[Phase0.5 SR] Loading RealESRGAN_x2plus FP16 ({sr_weights_path})...", flush=True)
            sr_model_holder.append(_load_realesrgan_x2plus(sr_weights_path))
        sr_model = sr_model_holder[0]

        with TemporaryDirectory(prefix="wide-sr-raw-", dir=out_dir.parent) as tmp_s:
            tmp_dir = Path(tmp_s)
            vf = f"select='between(n\\,{start_f}\\,{end_f - 1})',setpts=N/FRAME_RATE/TB"
            _run_cmd([
                "ffmpeg", "-y", "-v", "error", "-i", str(video_path),
                "-vf", vf, "-vsync", "0", "-start_number", "0",
                str(tmp_dir / "src_%04d.png"),
            ])
            src_paths = sorted(tmp_dir.glob("src_*.png"))
            if not src_paths:
                raise RuntimeError(f"Decoded 0 native frames from {video_path} slice [{start_f}:{end_f})")

            vram_gb = torch.cuda.get_device_properties(0).total_memory / 1e9 if torch.cuda.is_available() else 0.0
            sr_bs = 2 if vram_gb >= 20.0 else 1
            io_pool = ThreadPoolExecutor(max_workers=6)
            futs: list[Future] = []

            def _write_out(bgr_img: np.ndarray, dst: Path) -> None:
                if bgr_img.shape[1] != target_w or bgr_img.shape[0] != target_h:
                    bgr_img = cv2.resize(bgr_img, (target_w, target_h), interpolation=cv2.INTER_LANCZOS4)
                if ext == "jpg":
                    ok = cv2.imwrite(str(dst), bgr_img, [cv2.IMWRITE_JPEG_QUALITY, 98])
                else:
                    ok = cv2.imwrite(str(dst), bgr_img, [cv2.IMWRITE_PNG_COMPRESSION, 1])
                if not ok:
                    raise OSError(f"Failed saving SR frame {dst}")

            try:
                for i in range(0, len(src_paths), sr_bs):
                    chunk = src_paths[i:i + sr_bs]
                    bgrs = [cv2.imread(str(p), cv2.IMREAD_COLOR) for p in chunk]
                    ups = _upscale_batch_realesrgan(sr_model, bgrs, target_height=target_h)
                    for j, up_bgr in enumerate(ups):
                        futs.append(io_pool.submit(_write_out, up_bgr, out_dir / f"raw_{i + j:04d}.{ext}"))
                    while len(futs) >= 12:
                        futs.pop(0).result()
                for fut in futs:
                    fut.result()
            finally:
                io_pool.shutdown(wait=True)
        paths = sorted(out_dir.glob(f"raw_*.{ext}"))

    if len(paths) < expected:
        if not paths:
            raise RuntimeError(f"Decoded 0 frames from {video_path} slice [{start_f}:{end_f})")
        while len(paths) < expected:
            dst = out_dir / f"raw_{len(paths):04d}.{ext}"
            shutil.copyfile(paths[-1], dst)
            paths.append(dst)
    elif len(paths) > expected:
        for extra in paths[expected:]:
            extra.unlink(missing_ok=True)
        paths = paths[:expected]

    marker.write_text(
        json.dumps({"start": start_f, "end": end_f, "w": target_w, "h": target_h, "count": len(paths), "sr": needs_sr}),
        encoding="utf-8",
    )
    return paths


def _vfi_positions_60fps(n_raw: int) -> list[float]:
    """Exact 2.5x expansion (24->60fps) within a single segment, preserving integer anchors."""
    n_out = round(n_raw * 2.5)
    return [min(float(n_raw - 1), k / 2.5) for k in range(n_out)]


def _gimm_vfi_infer_low_vram(
    vfi_model: Any,
    xs: Any,
    ci: list[Any],
    ts: list[Any],
    ds_factor: float,
    padder: Any,
) -> list[np.ndarray]:
    """Bit-identical inference to GIMMVFI_R.forward() that drops unused training outputs immediately,
    cutting 2560x1440 peak VRAM by ~45% so 12 GB GPUs never spill into Windows WDDM shared memory."""
    import inspect
    import torch

    gimm_mod = inspect.getmodule(vfi_model)
    resize_fn = gimm_mod.resize
    unnorm_fn = gimm_mod.unnormalize_flow

    full_size_img = None
    img_xs = xs
    if ds_factor is not None:
        full_size_img = xs
        img_xs = torch.cat(
            [
                resize_fn(xs[:, :, 0], scale_factor=ds_factor).unsqueeze(2),
                resize_fn(xs[:, :, 1], scale_factor=ds_factor).unsqueeze(2),
            ],
            dim=2,
        )

    normal_flows, flows, flow_scalers, features0, features1, corr_fn, _ = vfi_model.cal_bidirection_flow(
        255 * img_xs[:, :, 0], 255 * img_xs[:, :, 1], iters=vfi_model.raft_iter
    )
    normal_inr_flows = vfi_model.predict_flow(normal_flows, ci, ts, flows)
    flow_t = [unnorm_fn(normal_inr_flows[i], flow_scalers).squeeze() for i in range(len(ci))]
    del normal_flows, flows, flow_scalers, normal_inr_flows

    rgb_frames: list[np.ndarray] = []
    for idx in range(len(ci)):
        cur_flow_t = flow_t[idx]
        cur_t = ts[idx].reshape(-1, 1, 1, 1)
        if cur_flow_t.ndim != 4:
            cur_flow_t = cur_flow_t.unsqueeze(0)
        imgt_pred, flowt0_pred, flowt1_pred, others = vfi_model.frame_synthesize(
            img_xs,
            cur_flow_t,
            features0,
            features1,
            corr_fn,
            cur_t,
            full_img=full_size_img,
        )
        del flowt0_pred, flowt1_pred, others
        unpadded = padder.unpad(imgt_pred)
        rgb_u8 = (
            unpadded[0].clamp(0.0, 1.0).mul(255.0).round().byte()
            .permute(1, 2, 0).cpu().numpy()
        )
        rgb_frames.append(rgb_u8)
        del imgt_pred, unpadded

    del features0, features1, corr_fn, flow_t, img_xs
    return rgb_frames


def _run_phase1_decode_and_vfi(
    recipes: list[WideActionRecipe],
    tiers: list[str],
    input_root: Path,
    work_dir: Path,
    gimm_root: Path,
    vfi_ds: float = 0.5,
    sr_weights_path: Path = Path("/content/weights/RealESRGAN_x2plus.pth"),
    enable_sr: bool = True,
) -> dict[str, dict[str, Any]]:
    """Decode all trimmed 24fps segments (with Phase 0.5 RealESRGAN_x2plus 2x SR on <target clips) and run GIMM-VFI-R-P 24->60fps if `uhd` requested."""
    need_uhd = "uhd" in tiers
    raw_root = work_dir / "raw_segs"
    vfi_root = work_dir / "vfi60_segs"
    raw_root.mkdir(parents=True, exist_ok=True)
    if need_uhd:
        vfi_root.mkdir(parents=True, exist_ok=True)

    # First decode (and Phase 0.5 RealESRGAN 2x SR where < target) all trimmed 24fps raw segments
    seg_index: dict[str, dict[str, Any]] = {}
    sr_model_holder: list = []
    t_dec = time.time()
    try:
        for recipe in recipes:
            rec_info: dict[str, Any] = {"bg_24": [], "fg_24": [], "bg_60": [], "fg_60": [], "fg_raw_links": []}
            for s_idx in range(3):
                bg_mp4 = _resolve_clip_4k(input_root, recipe.slug, recipe.bg_clips[s_idx])
                bg_s, bg_e = recipe.bg_slices[s_idx]
                bg_dir = raw_root / recipe.slug / f"bg_seg{s_idx + 1}"
                bg_paths = _extract_trimmed_segment(
                    bg_mp4, bg_dir, bg_s, bg_e, BG_WORK_W, BG_WORK_H, "jpg",
                    sr_model_holder=sr_model_holder, sr_weights_path=sr_weights_path, enable_sr=enable_sr,
                )
                rec_info["bg_24"].append(bg_paths)

                fg_mp4 = _resolve_clip_4k(input_root, recipe.slug, recipe.fg_clips[s_idx])
                fg_s, fg_e = recipe.fg_slices[s_idx]
                fg_dir = raw_root / recipe.slug / f"fg_seg{s_idx + 1}"
                # FG 1080x1920 is already ~2x above rendered 710px UHD character height; skip redundant 2x SR on >=1920p FG
                fg_src_w, fg_src_h = _probe_video_dims(fg_mp4)
                fg_need_sr = enable_sr and (fg_src_h < 1920)
                fg_paths = _extract_trimmed_segment(
                    fg_mp4, fg_dir, fg_s, fg_e, FG_WORK_W, FG_WORK_H, "png",
                    sr_model_holder=sr_model_holder, sr_weights_path=sr_weights_path, enable_sr=fg_need_sr,
                )
                rec_info["fg_24"].append(fg_paths)
            seg_index[recipe.key] = rec_info
            print(
                f"[Decode+SR 24fps] {recipe.key:20s}: BG={[len(x) for x in rec_info['bg_24']]} "
                f"FG={[len(x) for x in rec_info['fg_24']]} | elapsed={(time.time()-t_dec)/60:.1f}m",
                flush=True,
            )
    finally:
        if sr_model_holder:
            del sr_model_holder[:]
            gc.collect()
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
    print(f"[Decode+SR 24fps] Complete in {(time.time() - t_dec)/60:.1f} min", flush=True)

    if not need_uhd:
        return seg_index

    # Run GIMM-VFI-R-P FP16 per trimmed segment BEFORE splicing
    import torch
    from tools.colab_vfi60_build import _load_gimm_vfi

    vfi_model = None
    InputPadder = None
    io_pool = ThreadPoolExecutor(max_workers=6)
    t_vfi = time.time()

    def _save_frame(bgr: np.ndarray, dst: Path, ext: str) -> None:
        if ext == "jpg":
            ok = cv2.imwrite(str(dst), bgr, [cv2.IMWRITE_JPEG_QUALITY, 98])
        else:
            ok = cv2.imwrite(str(dst), bgr, [cv2.IMWRITE_PNG_COMPRESSION, 1])
        if not ok:
            raise OSError(f"Failed writing VFI frame {dst}")

    try:
        total_segs = len(recipes) * 6
        done_segs = 0
        # Run ALL 2560x1440 BG segments first, flush CUDA cache, then ALL 1080x1920 FG segments
        # to prevent cross-resolution PyTorch allocator fragmentation / WDDM shared-memory spill on 12 GB GPUs.
        for kind, ext in (("bg", "jpg"), ("fg", "png")):
            if vfi_model is not None:
                gc.collect()
                torch.cuda.empty_cache()
            for recipe in recipes:
                rec_info = seg_index[recipe.key]
                for s_idx in range(3):
                    done_segs += 1
                    raw_paths: list[Path] = rec_info[f"{kind}_24"][s_idx]
                    n_raw = len(raw_paths)
                    positions = _vfi_positions_60fps(n_raw)
                    out_dir = vfi_root / recipe.slug / f"{kind}_seg{s_idx + 1}"
                    marker = out_dir / "_done.json"

                    # Map each 60fps index to either direct raw path (zero duplicate disk/BiRefNet work!)
                    # or an interpolated file in out_dir.
                    pair_jobs: dict[int, list[tuple[int, float]]] = {}
                    resolved_paths: list[Path] = []
                    for out_i, pos in enumerate(positions):
                        lo = max(0, min(int(math.floor(pos)), n_raw - 1))
                        frac = pos - lo
                        if frac < 0.025 or lo >= n_raw - 1:
                            resolved_paths.append(raw_paths[lo])
                        elif frac > 0.975:
                            resolved_paths.append(raw_paths[min(lo + 1, n_raw - 1)])
                        else:
                            dst = out_dir / f"vfi_{out_i:04d}.{ext}"
                            resolved_paths.append(dst)
                            pair_jobs.setdefault(lo, []).append((out_i, float(frac)))

                    need_interp = [
                        out_dir / f"vfi_{out_i:04d}.{ext}"
                        for jobs in pair_jobs.values()
                        for out_i, _ in jobs
                    ]
                    cached_ok = False
                    if marker.is_file():
                        try:
                            meta = json.loads(marker.read_text(encoding="utf-8"))
                            if meta.get("n_raw") == n_raw and meta.get("n_out") == len(positions):
                                if all(p.is_file() for p in need_interp):
                                    cached_ok = True
                        except Exception:
                            pass

                    if cached_ok:
                        rec_info[f"{kind}_60"].append(resolved_paths)
                        print(
                            f"[Phase1 VFI {done_segs:02d}/{total_segs}] {recipe.slug}/{kind}_seg{s_idx + 1}: "
                            f"CACHED ({len(positions)}f, interp={len(need_interp)})",
                            flush=True,
                        )
                        continue

                    t0 = time.time()
                    out_dir.mkdir(parents=True, exist_ok=True)
                    marker.unlink(missing_ok=True)
                    if vfi_model is None:
                        print("[Phase1 VFI] Loading GIMM-VFI-R-P FP16 on CUDA...", flush=True)
                        vfi_model, InputPadder = _load_gimm_vfi(gimm_root)

                    futures: list[Future] = []
                    prev_idx = -1
                    prev_t = None
                    for lo_idx in sorted(pair_jobs):
                        jobs = pair_jobs[lo_idx]
                        if prev_idx == lo_idx and prev_t is not None:
                            t0_img = prev_t
                        else:
                            bgr0 = cv2.imread(str(raw_paths[lo_idx]), cv2.IMREAD_COLOR)
                            rgb0 = cv2.cvtColor(bgr0, cv2.COLOR_BGR2RGB)
                            t0_img = torch.from_numpy(rgb0).permute(2, 0, 1).float().unsqueeze(0).div_(255.0).cuda()

                        bgr1 = cv2.imread(str(raw_paths[lo_idx + 1]), cv2.IMREAD_COLOR)
                        rgb1 = cv2.cvtColor(bgr1, cv2.COLOR_BGR2RGB)
                        t1_img = torch.from_numpy(rgb1).permute(2, 0, 1).float().unsqueeze(0).div_(255.0).cuda()
                        prev_idx = lo_idx + 1
                        prev_t = t1_img

                        padder = InputPadder(t0_img.shape, 32)
                        p0, p1 = padder.pad(t0_img, t1_img)
                        xs = torch.cat((p0.unsqueeze(2), p1.unsqueeze(2)), dim=2)
                        t_vals = [tv for _, tv in jobs]

                        with torch.inference_mode(), torch.amp.autocast("cuda", dtype=torch.float16):
                            ci = [
                                (
                                    vfi_model.sample_coord_input(
                                        1, xs.shape[-2:], [tv], device=xs.device, upsample_ratio=vfi_ds
                                    ),
                                    None,
                                )
                                for tv in t_vals
                            ]
                            ts = [tv * torch.ones(1, device=xs.device, dtype=torch.float32) for tv in t_vals]
                            rgb_preds = _gimm_vfi_infer_low_vram(vfi_model, xs, ci, ts, vfi_ds, padder)

                        for (out_i, _), rgb_u8 in zip(jobs, rgb_preds):
                            bgr_u8 = cv2.cvtColor(rgb_u8, cv2.COLOR_RGB2BGR)
                            futures.append(io_pool.submit(_save_frame, bgr_u8, out_dir / f"vfi_{out_i:04d}.{ext}", ext))
                        while len(futures) >= 16:
                            futures.pop(0).result()
                        del xs, p0, p1, ci, ts, rgb_preds

                    del prev_t
                    for fut in futures:
                        fut.result()
                    torch.cuda.empty_cache()
                    marker.write_text(
                        json.dumps({"n_raw": n_raw, "n_out": len(positions), "interp": len(need_interp)}),
                        encoding="utf-8",
                    )
                    rec_info[f"{kind}_60"].append(resolved_paths)
                    dt = time.time() - t0
                    elapsed = time.time() - t_vfi
                    print(
                        f"[Phase1 VFI {done_segs:02d}/{total_segs}] {recipe.slug}/{kind}_seg{s_idx + 1}: "
                        f"{n_raw}->{len(positions)}f (interp={len(need_interp)}) in {dt:.1f}s | elapsed={elapsed/60:.1f}m",
                        flush=True,
                    )
    finally:
        io_pool.shutdown(wait=True)
        if vfi_model is not None:
            del vfi_model
        gc.collect()
        torch.cuda.empty_cache()

    print(f"[Phase1 VFI] COMPLETE in {(time.time() - t_vfi)/60:.1f} min!", flush=True)
    return seg_index


def _alpha_path_for(alpha_root: Path, recipe_slug: str, fg_path: Path) -> Path:
    seg_name = fg_path.parent.name
    kind_tag = "vfi" if fg_path.name.startswith("vfi_") else "raw"
    return alpha_root / recipe_slug / seg_name / f"{kind_tag}_{fg_path.stem}.png"


def _run_phase2_birefnet(
    recipes: list[WideActionRecipe],
    tiers: list[str],
    seg_index: dict[str, dict[str, Any]],
    work_dir: Path,
    birefnet_batch: int = 0,
) -> dict[Path, Path]:
    """Run ZhengPeng7/BiRefNet_HR-matting FP16 @ native 1152x2048 on all unique FG frames."""
    import torch
    from transformers import AutoModelForImageSegmentation

    alpha_root = work_dir / "fg_alphas"
    alpha_root.mkdir(parents=True, exist_ok=True)
    need_24 = any(t in tiers for t in ("standard", "hd"))
    need_60 = "uhd" in tiers

    unique_jobs: list[tuple[str, Path, Path]] = []
    seen: set[Path] = set()
    alpha_map: dict[Path, Path] = {}
    for recipe in recipes:
        rec = seg_index[recipe.key]
        sources: list[list[Path]] = []
        if need_24:
            sources.extend(rec["fg_24"])
        if need_60:
            sources.extend(rec["fg_60"])
        for seg_paths in sources:
            for p in seg_paths:
                ap = _alpha_path_for(alpha_root, recipe.slug, p)
                alpha_map[p] = ap
                if p not in seen:
                    seen.add(p)
                    if not ap.is_file():
                        unique_jobs.append((recipe.slug, p, ap))

    total_unique = len(seen)
    print(
        f"[Phase2 BiRefNet] Unique FG frames={total_unique}, pending={len(unique_jobs)} "
        f"(cached={total_unique - len(unique_jobs)})",
        flush=True,
    )
    if not unique_jobs:
        return alpha_map

    if birefnet_batch <= 0:
        vram_gb = torch.cuda.get_device_properties(0).total_memory / 1e9 if torch.cuda.is_available() else 0.0
        birefnet_batch = 4 if vram_gb >= 32.0 else (2 if vram_gb >= 20.0 else 1)

    print(f"[Phase2 BiRefNet] Loading ZhengPeng7/BiRefNet_HR-matting FP16 (1152x2048, batch={birefnet_batch})...", flush=True)
    model = (
        AutoModelForImageSegmentation.from_pretrained("ZhengPeng7/BiRefNet_HR-matting", trust_remote_code=True)
        .to("cuda", dtype=torch.float16)
        .eval()
    )
    mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
    std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
    io_pool = ThreadPoolExecutor(max_workers=6)
    t_phase = time.time()

    def _save_alpha(arr: np.ndarray, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not cv2.imwrite(str(dst), arr, [cv2.IMWRITE_PNG_COMPRESSION, 1]):
            raise OSError(f"Failed writing alpha {dst}")

    def _infer_chunk(chunk: list[tuple[str, Path, Path]]) -> list[np.ndarray]:
        nonlocal birefnet_batch
        tensors = []
        for _, src_p, _ in chunk:
            bgr = cv2.imread(str(src_p), cv2.IMREAD_COLOR)
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            if rgb.shape[1] != FG_WORK_W or rgb.shape[0] != FG_WORK_H:
                rgb = cv2.resize(rgb, (FG_WORK_W, FG_WORK_H), interpolation=cv2.INTER_LINEAR)
            norm = (rgb.astype(np.float32) / 255.0 - mean) / std
            tensors.append(torch.from_numpy(norm).permute(2, 0, 1))
        inp = torch.stack(tensors, dim=0).to("cuda", dtype=torch.float16)
        try:
            with torch.inference_mode():
                preds = model(inp)[-1].sigmoid()[:, 0].float().cpu().numpy()
        except torch.cuda.OutOfMemoryError:
            del inp
            torch.cuda.empty_cache()
            if len(chunk) == 1:
                raise
            print(f"[Phase2 BiRefNet] OOM at batch={len(chunk)}, falling back to batch=1", flush=True)
            birefnet_batch = 1
            return [_infer_chunk([item])[0] for item in chunk]
        del inp
        return [np.clip(np.rint(p * 255.0), 0.0, 255.0).astype(np.uint8) for p in preds]

    try:
        futures: list[Future] = []
        idx = 0
        last_log = time.time()
        while idx < len(unique_jobs):
            bs = max(1, birefnet_batch)
            chunk = unique_jobs[idx:idx + bs]
            alphas = _infer_chunk(chunk)
            for (_, _, dst_p), alpha_u8 in zip(chunk, alphas):
                futures.append(io_pool.submit(_save_alpha, alpha_u8, dst_p))
            while len(futures) >= 24:
                futures.pop(0).result()
            idx += len(chunk)
            if time.time() - last_log >= 20.0 or idx == len(unique_jobs):
                elapsed = time.time() - t_phase
                rate = idx / max(elapsed, 0.1)
                eta = (len(unique_jobs) - idx) / max(rate, 0.01)
                print(
                    f"[Phase2 BiRefNet] {idx:4d}/{len(unique_jobs)} ({rate:.1f} f/s) | "
                    f"elapsed={elapsed/60:.1f}m ETA={eta/60:.1f}m",
                    flush=True,
                )
                last_log = time.time()
        for fut in futures:
            fut.result()
    finally:
        io_pool.shutdown(wait=True)
        del model
        gc.collect()
        torch.cuda.empty_cache()

    print(f"[Phase2 BiRefNet] COMPLETE in {(time.time() - t_phase)/60:.1f} min!", flush=True)
    return alpha_map


# ---------------------------------------------------------------------------
# Phase 3: Timeline planning (recipe-exact) & True Transparent RGBA Composite
# ---------------------------------------------------------------------------

# Each timeline entry is a list of (seg_idx, float_pos, weight) tuples to blend.
TimelineSpec = list[list[tuple[int, float, float]]]


def _smooth_tail_positions(start_idx: float, mid_idx: float, end_idx: float, out_len: int) -> list[float]:
    """Exact Hermite/smoothstep tail-compression curve matching composite_plan_a_preview_v3.py."""
    active_src = float(mid_idx - start_idx)
    tail_src = float(end_idx - mid_idx)
    tail_out = max(12, min(out_len // 4, int(round(out_len - active_src))))
    active_out = out_len - tail_out
    if active_out < 10:
        return [float(x) for x in np.linspace(float(start_idx), float(end_idx), out_len)]

    v0 = active_src / active_out
    avg_tail_v = tail_src / tail_out
    dv = max(0.0, 2.0 * (avg_tail_v - v0))
    ts: list[float] = [start_idx + v0 * k for k in range(active_out)]
    raw_tail = []
    for k in range(1, tail_out + 1):
        u = k / tail_out
        raw_tail.append(v0 * u + dv * (u**3 - 0.5 * u**4))
    scale = tail_src / max(1e-6, raw_tail[-1])
    for val in raw_tail:
        ts.append(mid_idx + val * scale)
    return ts


def _join_timelines(
    t1: TimelineSpec, t2: TimelineSpec, t3: TimelineSpec, ov: int, *, cosine: bool
) -> TimelineSpec:
    def join_two(a: TimelineSpec, b: TimelineSpec) -> TimelineSpec:
        if ov <= 0:
            return a + b
        out: TimelineSpec = list(a[:-ov])
        for k in range(ov):
            u = (k + 1) / (ov + 1)
            w = (0.5 - 0.5 * math.cos(math.pi * u)) if cosine else u
            merged = [(s, p, wt * (1.0 - w)) for s, p, wt in a[len(a) - ov + k]]
            merged.extend((s, p, wt * w) for s, p, wt in b[k])
            out.append(merged)
        out.extend(b[ov:])
        return out

    return join_two(join_two(t1, t2), t3)


def _build_action_timelines(
    recipe: WideActionRecipe,
    bg_lens: list[int],
    fg_lens: list[int],
    fps: int,
) -> tuple[TimelineSpec, TimelineSpec, int, int]:
    """Build exact BG and FG frame-blend timelines plus seam frame indices for QA."""
    scale = fps / 24.0
    if recipe.splice_mode == "smooth_retime":
        rp = recipe.retime_params or {}
        s1_len = round(rp["seg1_len_24"] * scale)
        s2_len = round(rp["seg2_len_24"] * scale)
        s3_len = round(rp["seg3_len_24"] * scale)
        ov = max(1, round(recipe.bg_ov_24 * scale))

        bg1_ts = _smooth_tail_positions(0.0, rp["bg1_mid_rel"] * scale, min(bg_lens[0] - 1, rp["bg1_end_rel"] * scale), s1_len)
        fg1_ts = _smooth_tail_positions(0.0, rp["fg1_mid_rel"] * scale, min(fg_lens[0] - 1, rp["fg1_end_rel"] * scale), s1_len)
        bg2_ts = _smooth_tail_positions(0.0, rp["bg2_mid_rel"] * scale, min(bg_lens[1] - 1, rp["bg2_end_rel"] * scale), s2_len)
        fg2_ts = [float(x) for x in np.linspace(0.0, min(fg_lens[1] - 1, rp["fg2_end_rel"] * scale), s2_len)]
        bg3_ts = [min(float(bg_lens[2] - 1), float(i)) for i in range(s3_len)]
        fg3_ts = [min(float(fg_lens[2] - 1), float(i)) for i in range(s3_len)]

        bg_tl = _join_timelines(
            [[(0, p, 1.0)] for p in bg1_ts],
            [[(1, p, 1.0)] for p in bg2_ts],
            [[(2, p, 1.0)] for p in bg3_ts],
            ov=ov,
            cosine=False,
        )
        fg_tl = _join_timelines(
            [[(0, p, 1.0)] for p in fg1_ts],
            [[(1, p, 1.0)] for p in fg2_ts],
            [[(2, p, 1.0)] for p in fg3_ts],
            ov=ov,
            cosine=False,
        )
        seam1 = s1_len - ov
        seam2 = seam1 + s2_len - ov
        return bg_tl, fg_tl, seam1, seam2

    bg_ov = max(1, round(recipe.bg_ov_24 * scale))
    fg_ov = max(1, round(recipe.fg_ov_24 * scale))
    bg_tl = _join_timelines(
        [[(0, float(i), 1.0)] for i in range(bg_lens[0])],
        [[(1, float(i), 1.0)] for i in range(bg_lens[1])],
        [[(2, float(i), 1.0)] for i in range(bg_lens[2])],
        ov=bg_ov,
        cosine=True,
    )
    fg_core = _join_timelines(
        [[(0, float(i), 1.0)] for i in range(fg_lens[0])],
        [[(1, float(i), 1.0)] for i in range(fg_lens[1])],
        [[(2, float(i), 1.0)] for i in range(fg_lens[2])],
        ov=fg_ov,
        cosine=True,
    )

    pad_pre = round(recipe.fg_pad_pre_24 * scale)
    pad_post = round(recipe.fg_pad_post_24 * scale)
    fg_tl = [fg_core[0]] * pad_pre + fg_core + [fg_core[-1]] * pad_post

    # Guarantee exact len(bg_tl) == len(fg_tl) using ONLY outer static-idle / pure-black padding (never shifting internal seams!)
    if len(fg_tl) < len(bg_tl):
        diff = len(bg_tl) - len(fg_tl)
        extra_pre = diff // 3
        extra_post = diff - extra_pre
        fg_tl = [fg_tl[0]] * extra_pre + fg_tl + [fg_tl[-1]] * extra_post
    elif len(bg_tl) < len(fg_tl):
        diff = len(fg_tl) - len(bg_tl)
        extra_pre = diff // 3
        extra_post = diff - extra_pre
        # (-1, 0.0, 1.0) signals pure transparent black BG frame
        bg_tl = [[(-1, 0.0, 1.0)]] * extra_pre + bg_tl + [[(-1, 0.0, 1.0)]] * extra_post

    seam1 = bg_lens[0] - bg_ov
    seam2 = seam1 + bg_lens[1] - bg_ov
    return bg_tl, fg_tl, seam1, seam2


def _cosmic_vignette_soft(h: int, w: int, exp: float = 3.0) -> np.ndarray:
    yy = np.linspace(-1.0, 1.0, h, dtype=np.float32)[:, None]
    xx = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
    margin_xy = 16.0 * (h / 720.0)
    sx = (w - margin_xy) / w
    sy = (h - margin_xy) / h
    dist = np.power(np.power(np.abs(xx / sx), exp) + np.power(np.abs(yy / sy), exp), 1.0 / exp)
    t = np.clip((1.0 - dist) / 0.28, 0.0, 1.0)
    m = t * t * (3.0 - 2.0 * t)
    b = max(4, int(round(4 * h / 720.0)))
    m[:b, :] = m[-b:, :] = m[:, :b] = m[:, -b:] = 0.0
    return m


def _build_action_audio(
    recipe: WideActionRecipe,
    input_root: Path,
    override_dir: Path | None,
    dur_sec: float,
    out_wav: Path,
) -> None:
    """Build exact 48kHz stereo PCM WAV synced to the action timeline (< 8 MiB)."""
    if recipe.override_audio is not None:
        src_wav = _resolve_override_audio(input_root, override_dir, recipe.slug, recipe.override_audio)
        af = (
            f"aresample=48000,aformat=channel_layouts=stereo,"
            f"apad=whole_dur={dur_sec:.6f},atrim=0:{dur_sec:.6f}"
        )
        _run_cmd([
            "ffmpeg", "-y", "-v", "error", "-i", str(src_wav),
            "-af", af, "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(out_wav),
        ])
    else:
        bg_mp4s = [_resolve_clip_4k(input_root, recipe.slug, c) for c in recipe.bg_clips]
        if recipe.splice_mode == "smooth_retime":
            rp = recipe.retime_params or {}
            d1 = rp["seg1_len_24"] / 24.0
            d2 = rp["seg2_len_24"] / 24.0
            d3 = rp["seg3_len_24"] / 24.0
            xf = float(rp.get("audio_xf_sec", 0.12))
            s0, e0 = recipe.bg_slices[0][0], recipe.bg_slices[0][0] + rp["bg1_end_rel"]
            s1, e1 = recipe.bg_slices[1][0], recipe.bg_slices[1][0] + rp["bg2_end_rel"]
            atempo1 = rp["bg1_end_rel"] / float(rp["seg1_len_24"])
            atempo2 = rp["bg2_end_rel"] / float(rp["seg2_len_24"])
            fc = (
                f"[0:a]aresample=48000,aformat=channel_layouts=stereo,atrim={s0/24.0:.4f}:{e0/24.0:.4f},asetpts=PTS-STARTPTS,"
                f"atempo={atempo1:.5f},atrim=0:{d1:.4f},asetpts=PTS-STARTPTS[a0];"
                f"[1:a]aresample=48000,aformat=channel_layouts=stereo,atrim={s1/24.0:.4f}:{e1/24.0:.4f},asetpts=PTS-STARTPTS,"
                f"atempo={atempo2:.5f},atrim=0:{d2:.4f},asetpts=PTS-STARTPTS[a1];"
                f"[2:a]aresample=48000,aformat=channel_layouts=stereo,atrim=0:{d3:.4f},asetpts=PTS-STARTPTS[a2];"
                f"[a0][a1]acrossfade=d={xf:.4f}:c1=tri:c2=tri[a01];"
                f"[a01][a2]acrossfade=d={xf:.4f}:c1=tri:c2=tri,"
                f"loudnorm=I=-16:TP=-1.5:LRA=11,"
                f"afade=t=in:st=0:d=0.05,"
                f"afade=t=out:st={max(0.1, dur_sec - 0.35):.3f}:d=0.35,"
                f"apad=whole_dur={dur_sec:.6f},atrim=0:{dur_sec:.6f}[aout]"
            )
        else:
            xf = recipe.bg_ov_24 / 24.0
            (s0, e0), (s1, e1), (s2, e2) = recipe.bg_slices
            fc = (
                f"[0:a]aresample=48000,aformat=channel_layouts=stereo,atrim={s0/24.0:.4f}:{e0/24.0:.4f},asetpts=PTS-STARTPTS[a0];"
                f"[1:a]aresample=48000,aformat=channel_layouts=stereo,atrim={s1/24.0:.4f}:{e1/24.0:.4f},asetpts=PTS-STARTPTS[a1];"
                f"[2:a]aresample=48000,aformat=channel_layouts=stereo,atrim={s2/24.0:.4f}:{e2/24.0:.4f},asetpts=PTS-STARTPTS[a2];"
                f"[a0][a1]acrossfade=d={xf:.4f}:c1=tri:c2=tri[a01];"
                f"[a01][a2]acrossfade=d={xf:.4f}:c1=tri:c2=tri,"
                f"loudnorm=I=-16:TP=-1.5:LRA=11,"
                f"afade=t=in:st=0:d=0.05,"
                f"afade=t=out:st={max(0.1, dur_sec - 0.35):.3f}:d=0.35,"
                f"apad=whole_dur={dur_sec:.6f},atrim=0:{dur_sec:.6f}[aout]"
            )
        _run_cmd([
            "ffmpeg", "-y", "-v", "error",
            "-i", str(bg_mp4s[0]), "-i", str(bg_mp4s[1]), "-i", str(bg_mp4s[2]),
            "-filter_complex", fc, "-map", "[aout]",
            "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(out_wav),
        ])

    size = out_wav.stat().st_size
    if size <= 0 or size > _MAX_AUDIO_BYTES:
        raise ValueError(f"Audio {out_wav.name} size {size} bytes exceeds limit {_MAX_AUDIO_BYTES}")


class _LRUCache:
    def __init__(self, cap: int = 8) -> None:
        self.cap = cap
        self._data: dict[Any, Any] = {}
        self._order: list[Any] = []

    def get(self, key: Any) -> Any | None:
        return self._data.get(key)

    def put(self, key: Any, val: Any) -> None:
        if key in self._data:
            self._order.remove(key)
        elif len(self._order) >= self.cap:
            old = self._order.pop(0)
            self._data.pop(old, None)
        self._data[key] = val
        self._order.append(key)


def _fg_to_premult(
    rgb_u8: np.ndarray,
    alpha_u8: np.ndarray,
    studio_gray: np.ndarray,
    rescue_fire_ring: bool,
) -> np.ndarray:
    rgb = rgb_u8.astype(np.float32)
    a_c = np.clip(alpha_u8.astype(np.float32) / 255.0, 0.0, 1.0)
    if rescue_fire_ring:
        warm = rgb[:, :, 0] - rgb[:, :, 2]
        fire_a = np.clip((warm - 32.0) / 85.0, 0.0, 1.0) * np.clip((rgb[:, :, 0] - 145.0) / 55.0, 0.0, 1.0)
        a_c = np.maximum(a_c, fire_a)
    edge = (a_c > 0.02) & (a_c < 0.96)
    if np.any(edge):
        ea = a_c[edge, None]
        rgb[edge] = np.clip((rgb[edge] - (1.0 - ea) * studio_gray) / np.maximum(ea, 0.15), 0.0, 255.0)
    a_c = np.where(a_c < 0.03, 0.0, a_c)
    pm = np.empty((rgb.shape[0], rgb.shape[1], 4), dtype=np.float32)
    pm[:, :, :3] = rgb * a_c[:, :, None]
    pm[:, :, 3] = a_c
    return pm


def _downsample_rgba_premult(rgba_u8: np.ndarray, w: int, h: int) -> np.ndarray:
    """Premultiplied INTER_AREA downsample (2560x1440 -> 1280x720) with ZERO dark alpha fringes."""
    f = rgba_u8.astype(np.float32)
    a = f[:, :, 3:4] / 255.0
    pm = np.empty_like(f)
    pm[:, :, :3] = f[:, :, :3] * a
    pm[:, :, 3] = a[:, :, 0]
    small = cv2.resize(pm, (w, h), interpolation=cv2.INTER_AREA)
    sa = np.clip(small[:, :, 3], 0.0, 1.0)
    out = np.zeros((h, w, 4), dtype=np.uint8)
    vis = sa > 0.008
    if np.any(vis):
        out[vis, :3] = np.clip(np.rint(small[vis, :3] / np.maximum(sa[vis, None], 1e-4)), 0, 255).astype(np.uint8)
        out[vis, 3] = np.clip(np.rint(sa[vis] * 255.0), 0, 255).astype(np.uint8)
    return out


def _composite_over_backdrop(rgba_u8: np.ndarray, bg_rgb: tuple[int, int, int]) -> np.ndarray:
    a = rgba_u8[:, :, 3:4].astype(np.float32) / 255.0
    bg = np.array(bg_rgb, dtype=np.float32)[None, None, :]
    comp = bg * (1.0 - a) + rgba_u8[:, :, :3].astype(np.float32) * a
    return np.clip(np.rint(comp), 0, 255).astype(np.uint8)


def _save_strip_webp(strip_rgba: np.ndarray, dst: Path, quality: int, method: int, alpha_quality: int = 100) -> None:
    Image.fromarray(strip_rgba, mode="RGBA").save(
        dst, format="WEBP", quality=quality, alpha_quality=alpha_quality, method=method, lossless=False
    )


def _composite_action_stream(
    recipe: WideActionRecipe,
    bg_segs: list[list[Path]],
    fg_segs: list[list[Path]],
    alpha_map: dict[Path, Path],
    fps: int,
    tier_targets: list[tuple[str, Path]],  # e.g. [("hd", hd_dir), ("standard", std_dir)] or [("uhd", uhd_dir)]
    qa_dir: Path,
    write_qa: bool,
) -> dict[str, dict[str, Any]]:
    """Stream-composite one action at 2560x1440 true RGBA and encode rowStrips for target tiers."""
    bg_lens = [len(s) for s in bg_segs]
    fg_lens = [len(s) for s in fg_segs]
    bg_tl, fg_tl, seam1, seam2 = _build_action_timelines(recipe, bg_lens, fg_lens, fps)
    n = len(bg_tl)
    assert len(fg_tl) == n

    # Measure exact 1:1 standing scale lock + studio_gray from FG seg1 frame 0 (1152x2048)
    fg0_bgr = cv2.imread(str(fg_segs[0][0]), cv2.IMREAD_COLOR)
    fg0_rgb = cv2.cvtColor(fg0_bgr, cv2.COLOR_BGR2RGB)
    studio_gray = np.median(
        np.concatenate([fg0_rgb[:48, :48].reshape(-1, 3), fg0_rgb[:48, -48:].reshape(-1, 3)]),
        axis=0,
    ).astype(np.float32)
    a0 = cv2.imread(str(alpha_map[fg_segs[0][0]]), cv2.IMREAD_GRAYSCALE).astype(np.float32) / 255.0
    x_l = int(round(FG_WORK_W * 260 / 720.0))
    x_r = int(round(FG_WORK_W * 460 / 720.0))
    ys_c, _ = np.where(a0[:, x_l:x_r] >= 0.25)
    if len(ys_c) == 0:
        ys_c, _ = np.where(a0 >= 0.20)
    f0_h = float(ys_c.max() - ys_c.min())
    f0_ymax = float(ys_c.max())
    xh_l = int(round(FG_WORK_W * 240 / 720.0))
    xh_r = int(round(FG_WORK_W * 480 / 720.0))
    _, xs_head = np.where(a0[int(ys_c.min()):int(ys_c.min() + f0_h * 0.20), xh_l:xh_r] >= 0.25)
    f0_cx = (xh_l + float(xs_head.min() + xs_head.max()) / 2.0) if len(xs_head) else (FG_WORK_W / 2.0)

    fg_scale = UHD_CHAR_H / max(1.0, f0_h)
    fg_w_s = int(round(FG_WORK_W * fg_scale))
    fg_h_s = int(round(FG_WORK_H * fg_scale))
    dest_x = int(round(UHD_CX - f0_cx * fg_scale))
    dest_y = int(round(UHD_Y_FEET - f0_ymax * fg_scale))

    sx0, sy0 = max(0, -dest_x), max(0, -dest_y)
    dx0, dy0 = max(0, dest_x), max(0, dest_y)
    cw = min(fg_w_s - sx0, BG_WORK_W - dx0)
    ch = min(fg_h_s - sy0, BG_WORK_H - dy0)

    bg_cache = _LRUCache(cap=10)
    fg_cache = _LRUCache(cap=10)

    def _load_bg(seg_i: int, idx: int) -> np.ndarray:
        key = (seg_i, idx)
        v = bg_cache.get(key)
        if v is None:
            bgr = cv2.imread(str(bg_segs[seg_i][idx]), cv2.IMREAD_COLOR)
            v = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB).astype(np.float32)
            bg_cache.put(key, v)
        return v

    def _load_fg_pm(seg_i: int, idx: int) -> np.ndarray:
        key = (seg_i, idx)
        v = fg_cache.get(key)
        if v is None:
            p = fg_segs[seg_i][idx]
            bgr = cv2.imread(str(p), cv2.IMREAD_COLOR)
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            a_u8 = cv2.imread(str(alpha_map[p]), cv2.IMREAD_GRAYSCALE)
            v = _fg_to_premult(rgb, a_u8, studio_gray, recipe.rescue_fire_ring)
            fg_cache.put(key, v)
        return v

    def _sample_bg(entry: list[tuple[int, float, float]]) -> np.ndarray:
        acc = np.zeros((BG_WORK_H, BG_WORK_W, 3), dtype=np.float32)
        for seg_i, pos, wt in entry:
            if seg_i < 0 or wt <= 1e-6:
                continue
            seg_len = bg_lens[seg_i]
            p = float(np.clip(pos, 0.0, seg_len - 1.0))
            i0 = int(math.floor(p))
            i1 = min(i0 + 1, seg_len - 1)
            frac = p - i0
            if frac < 1e-4 or i0 == i1:
                acc += _load_bg(seg_i, i0) * wt
            else:
                acc += (_load_bg(seg_i, i0) * (1.0 - frac) + _load_bg(seg_i, i1) * frac) * wt
        return acc

    def _sample_fg_pm(entry: list[tuple[int, float, float]]) -> np.ndarray:
        acc = np.zeros((FG_WORK_H, FG_WORK_W, 4), dtype=np.float32)
        for seg_i, pos, wt in entry:
            if seg_i < 0 or wt <= 1e-6:
                continue
            seg_len = fg_lens[seg_i]
            p = float(np.clip(pos, 0.0, seg_len - 1.0))
            i0 = int(math.floor(p))
            i1 = min(i0 + 1, seg_len - 1)
            frac = p - i0
            if frac < 1e-4 or i0 == i1:
                acc += _load_fg_pm(seg_i, i0) * wt
            else:
                acc += (_load_fg_pm(seg_i, i0) * (1.0 - frac) + _load_fg_pm(seg_i, i1) * frac) * wt
        return acc

    # Precompute bg_full envelope for nebula_full_mix using fast downsampled luma pass
    bg_full = np.zeros(n, dtype=np.float32)
    if recipe.bg_mode == "nebula_full_mix":
        seg_lumas = []
        for s_i in range(3):
            sl = []
            for p in bg_segs[s_i]:
                im = cv2.imread(str(p), cv2.IMREAD_REDUCED_COLOR_8)
                sl.append(float(im.max(axis=2).mean()) / 255.0)
            seg_lumas.append(sl)
        raw_lumas = np.zeros(n, dtype=np.float32)
        for i, ent in enumerate(bg_tl):
            val = 0.0
            for seg_i, pos, wt in ent:
                if seg_i < 0:
                    continue
                i0 = max(0, min(int(round(pos)), bg_lens[seg_i] - 1))
                val += seg_lumas[seg_i][i0] * wt
            raw_lumas[i] = val
        bf = np.clip((raw_lumas - 0.14) / 0.28, 0.0, 1.0)
        bf = bf * bf * (3.0 - 2.0 * bf)
        bg_full = np.clip(gaussian_filter1d(bf, sigma=4.0 * (fps / 24.0)), 0.0, 1.0)

    # Precompute obsidian eclipse moon disc if needed
    moon_disc = None
    if recipe.bg_mode == "eclipse_moon":
        yy, xx = np.mgrid[0:BG_WORK_H, 0:BG_WORK_W]
        cy = 208.0 * (BG_WORK_H / 720.0)
        rad = 118.0 * (BG_WORK_H / 720.0)
        fea = 16.0 * (BG_WORK_H / 720.0)
        moon_dist = np.hypot(xx - (BG_WORK_W / 2.0), yy - cy)
        moon_disc = np.clip((rad - moon_dist) / fea, 0.0, 1.0).astype(np.float32)

    vig_exp = 3.2 if recipe.bg_mode == "nebula_full_mix" else 3.0
    vig = _cosmic_vignette_soft(BG_WORK_H, BG_WORK_W, exp=vig_exp)
    erode_k = np.ones((9, 9), np.uint8)  # 2x of 5x5 @ 720p

    # QA frame selection indices
    qa_overview_idx = set(int(x) for x in np.linspace(0, n - 1, 16))
    qa_face_idx = set(int(round(n * r)) for r in (0.0, 0.28, 0.56, 0.80))
    qa_seam_idx = set()
    for sc in (seam1, seam2):
        for off in range(-3, 3):
            qa_seam_idx.add(max(0, min(n - 1, sc + off)))
    qa_vfi_start = min(max(0, int(n * 0.42)), max(0, n - 8))
    qa_vfi_idx = set(range(qa_vfi_start, min(n, qa_vfi_start + 8))) if fps == 60 else set()

    qa_overview_frames: dict[int, np.ndarray] = {}
    qa_face_frames: dict[int, np.ndarray] = {}
    qa_seam_frames: dict[int, np.ndarray] = {}
    qa_vfi_frames: dict[int, np.ndarray] = {}

    # Streaming rowStrips buffers per tier target
    tier_states: dict[str, dict[str, Any]] = {}
    for tier_name, tier_dir in tier_targets:
        cfg = TIER_CONFIGS[tier_name]
        rows = math.ceil(n / cfg["cols"])
        if rows > _MAX_ROW_STRIPS:
            raise ValueError(f"{recipe.key}/{tier_name}: {rows} rowStrips exceeds limit {_MAX_ROW_STRIPS}")
        if cfg["cols"] * cfg["width"] > _MAX_ATLAS_DIMENSION:
            raise ValueError(f"{recipe.key}/{tier_name}: strip width exceeds {_MAX_ATLAS_DIMENSION}")
        tier_dir.mkdir(parents=True, exist_ok=True)
        tier_states[tier_name] = {
            "dir": tier_dir,
            "cfg": cfg,
            "buf": [],
            "strip_names": [],
        }

    pool = ThreadPoolExecutor(max_workers=10)
    futures: list[Future] = []
    t0 = time.time()

    def _flush_strip(tier_name: str) -> None:
        st = tier_states[tier_name]
        buf: list[np.ndarray] = st["buf"]
        if not buf:
            return
        cfg = st["cfg"]
        cols = cfg["cols"]
        w, h = cfg["width"], cfg["height"]
        strip = np.zeros((h, cols * w, 4), dtype=np.uint8)
        for c_i, fr in enumerate(buf):
            strip[:, c_i * w:(c_i + 1) * w, :] = fr
        row_idx = len(st["strip_names"])
        fname = f"wide_{recipe.slug}_r{row_idx:03d}.webp"
        st["strip_names"].append(fname)
        dst = st["dir"] / fname
        futures.append(
            pool.submit(
                _save_strip_webp, strip, dst, cfg["webp_quality"], cfg["webp_method"], cfg.get("alpha_quality", 100)
            )
        )
        st["buf"] = []
        while len(futures) >= 8:
            futures.pop(0).result()

    head_n = max(1, int(round(0.18 * fps)))
    tail_n = max(1, int(round(0.55 * fps)))
    tail_zero = max(2, int(round(0.08 * fps)))

    try:
        for i in range(n):
            if i < head_n:
                u = i / float(head_n)
                env_ht = u * u * (3.0 - 2.0 * u)
            elif i >= n - tail_zero:
                env_ht = 0.0
            elif i >= n - tail_n:
                u = (n - tail_zero - i) / float(max(1, tail_n - tail_zero))
                env_ht = u * u * (3.0 - 2.0 * u)
            else:
                env_ht = 1.0

            bg_rgb = _sample_bg(bg_tl[i])
            lum = bg_rgb.max(axis=2) / 255.0
            bg_luma_mean = float(lum.mean()) * env_ht

            if recipe.bg_mode == "nebula_full_mix":
                # Physically exact black-screen unpremultiplication: zero gray/black mud on #FFFFFF white desktops
                bg_a = np.power(np.clip((lum - 0.045) / 0.48, 0.0, 1.0), 0.82) * vig * env_ht
                bg_straight = np.where(
                    bg_a[:, :, None] > 0.01,
                    np.clip(bg_rgb / np.maximum(bg_a[:, :, None], 0.08), 0.0, 255.0),
                    0.0,
                )
            elif recipe.bg_mode == "eclipse_moon":
                a_add = np.power(np.clip((lum - 0.045) / 0.535, 0.0, 1.0), 0.85) * vig * env_ht
                t24 = i * (24.0 / fps)
                if t24 < 42.0:
                    me = 0.0
                elif t24 < 74.0:
                    u = (t24 - 42.0) / 32.0
                    me = u * u * (3.0 - 2.0 * u)
                elif t24 < 240.0:
                    me = 1.0
                elif t24 < 268.0:
                    u = 1.0 - (t24 - 240.0) / 28.0
                    me = u * u * (3.0 - 2.0 * u)
                else:
                    me = 0.0
                assert moon_disc is not None
                m_a = moon_disc * float(me) * 0.96 * env_ht
                bg_a = np.maximum(a_add, m_a)
                unprem = np.where(
                    a_add[:, :, None] > 0.01,
                    np.clip(bg_rgb / np.maximum(a_add[:, :, None], 0.08), 0.0, 255.0),
                    bg_rgb,
                )
                moon_w = np.clip(m_a * 1.4, 0.0, 1.0)[:, :, None]
                bg_straight = unprem * (1.0 - moon_w) + bg_rgb * moon_w
            else:
                bg_a = np.power(np.clip((lum - 0.045) / 0.535, 0.0, 1.0), 0.85) * vig * env_ht
                bg_straight = np.where(
                    bg_a[:, :, None] > 0.01,
                    np.clip(bg_rgb / np.maximum(bg_a[:, :, None], 0.08), 0.0, 255.0),
                    0.0,
                )

            bg_a = np.clip(bg_a, 0.0, 1.0)
            out_pm_rgb = bg_straight * bg_a[:, :, None]
            out_a = bg_a.copy()

            # Resize FG premultiplied RGBA to exact 1:1 UHD scale
            fg_pm = _sample_fg_pm(fg_tl[i])
            pm_s = cv2.resize(fg_pm, (fg_w_s, fg_h_s), interpolation=cv2.INTER_AREA)
            roi_a = np.clip(pm_s[:, :, 3], 0.0, 1.0)
            roi_fg = np.where(
                roi_a[:, :, None] > 0.01,
                np.clip(pm_s[:, :, :3] / np.maximum(roi_a[:, :, None], 1e-4), 0.0, 255.0),
                0.0,
            )

            if cw > 0 and ch > 0:
                rfg = roi_fg[sy0:sy0 + ch, sx0:sx0 + cw]
                ra = roi_a[sy0:sy0 + ch, sx0:sx0 + cw]
                rbg_pm = out_pm_rgb[dy0:dy0 + ch, dx0:dx0 + cw]
                rbg_a = out_a[dy0:dy0 + ch, dx0:dx0 + cw]

                if bg_luma_mean > 0.04:
                    # Transparent-safe inward directional light-wrap (zero black halo from transparent BG!)
                    eroded = cv2.erode(ra, erode_k)
                    inward_rim = np.clip(ra - eroded, 0.0, 1.0) * ra
                    bg_pm_blur = cv2.GaussianBlur(rbg_pm, (51, 51), 0)
                    bg_a_blur = cv2.GaussianBlur(rbg_a, (51, 51), 0)
                    bg_glow = np.clip(bg_pm_blur / np.maximum(bg_a_blur[:, :, None], 0.08), 0.0, 255.0)
                    vis_w = np.clip(bg_a_blur * 2.5, 0.0, 1.0)
                    wrap = min(0.28, bg_luma_mean * 0.65)
                    rim_w = (inward_rim * vis_w)[:, :, None] * wrap
                    rfg = np.clip(rfg * (1.0 - rim_w * 0.45) + bg_glow * rim_w, 0.0, 255.0)

                    # Gentle ambient tint weighted by visible BG presence
                    a_sum = float(bg_a_blur.sum())
                    if a_sum > 10.0:
                        amb = min(0.10, bg_luma_mean * 0.20)
                        bg_tint = np.clip(bg_pm_blur.sum(axis=(0, 1)) / a_sum, 0.0, 255.0)
                        rfg = rfg * (1.0 - amb) + np.clip(rfg * 0.68 + bg_tint * 0.52, 0.0, 255.0) * amb

                # Exact Porter-Duff FG over BG in premultiplied space
                inv_ra = 1.0 - ra
                out_pm_rgb[dy0:dy0 + ch, dx0:dx0 + cw] = rfg * ra[:, :, None] + rbg_pm * inv_ra[:, :, None]
                out_a[dy0:dy0 + ch, dx0:dx0 + cw] = ra + rbg_a * inv_ra

            # Un-premultiply cleanly to straight-alpha RGBA uint8
            frame_rgba = np.zeros((BG_WORK_H, BG_WORK_W, 4), dtype=np.uint8)
            vis = out_a > 0.008
            if np.any(vis):
                frame_rgba[vis, :3] = np.clip(
                    np.rint(out_pm_rgb[vis] / np.maximum(out_a[vis, None], 1e-4)), 0, 255
                ).astype(np.uint8)
                frame_rgba[vis, 3] = np.clip(np.rint(out_a[vis] * 255.0), 0, 255).astype(np.uint8)

            # Collect lightweight QA thumbnails
            if write_qa:
                if i in qa_overview_idx:
                    qa_overview_frames[i] = _downsample_rgba_premult(frame_rgba, 320, 180)
                if i in qa_face_idx:
                    # Native 1:1 440x520 crop centered on character upper body/face
                    cx_i = int(round(UHD_CX))
                    y_top = max(0, int(round(UHD_Y_FEET - UHD_CHAR_H - 40)))
                    qa_face_frames[i] = frame_rgba[y_top:y_top + 520, cx_i - 220:cx_i + 220].copy()
                if i in qa_seam_idx:
                    qa_seam_frames[i] = _downsample_rgba_premult(frame_rgba[120:1400, 480:2080], 320, 256)
                if i in qa_vfi_idx:
                    qa_vfi_frames[i] = _downsample_rgba_premult(frame_rgba[120:1400, 480:2080], 320, 256)

            # Push into target tier strip buffers
            for tier_name, _ in tier_targets:
                st = tier_states[tier_name]
                cfg = st["cfg"]
                if cfg["width"] == BG_WORK_W and cfg["height"] == BG_WORK_H:
                    st["buf"].append(frame_rgba)
                else:
                    st["buf"].append(_downsample_rgba_premult(frame_rgba, cfg["width"], cfg["height"]))
                if len(st["buf"]) >= cfg["cols"]:
                    _flush_strip(tier_name)

        for tier_name, _ in tier_targets:
            _flush_strip(tier_name)
        for fut in futures:
            fut.result()
    finally:
        pool.shutdown(wait=True)

    # Save QA contact sheets
    if write_qa:
        qa_dir.mkdir(parents=True, exist_ok=True)
        ordered_ov = [qa_overview_frames[k] for k in sorted(qa_overview_frames)]
        if len(ordered_ov) == 16:
            for tag, bg_col, txt_col in (
                ("white", (255, 255, 255), (20, 24, 34)),
                ("dark", (17, 21, 31), (235, 240, 250)),
            ):
                tiles = []
                for idx_k, fr in zip(sorted(qa_overview_frames), ordered_ov):
                    comp = _composite_over_backdrop(fr, bg_col)
                    bgr = cv2.cvtColor(comp, cv2.COLOR_RGB2BGR)
                    cv2.putText(
                        bgr, f"f{idx_k:03d} ({idx_k/fps:.2f}s)", (6, 20),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, txt_col[::-1], 1, cv2.LINE_AA,
                    )
                    tiles.append(bgr)
                grid = np.vstack([np.hstack(tiles[r * 4:(r + 1) * 4]) for r in range(4)])
                cv2.imwrite(str(qa_dir / f"{recipe.slug}_qa_{tag}.jpg"), grid, [cv2.IMWRITE_JPEG_QUALITY, 92])

        if qa_face_frames:
            face_tiles = []
            for idx_k in sorted(qa_face_frames):
                fr = qa_face_frames[idx_k]
                comp_d = _composite_over_backdrop(fr, (17, 21, 31))
                comp_w = _composite_over_backdrop(fr, (255, 255, 255))
                pair = np.vstack([comp_d, comp_w])
                bgr = cv2.cvtColor(pair, cv2.COLOR_RGB2BGR)
                cv2.putText(
                    bgr, f"1:1 f{idx_k:03d} ({idx_k/fps:.2f}s)", (8, 24),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255, 245, 120), 1, cv2.LINE_AA,
                )
                face_tiles.append(bgr)
            cv2.imwrite(str(qa_dir / f"{recipe.slug}_face_1to1.jpg"), np.hstack(face_tiles), [cv2.IMWRITE_JPEG_QUALITY, 94])

        if qa_seam_frames:
            rows_s = []
            for s_name, sc in (("Seam1", seam1), ("Seam2", seam2)):
                row_tiles = []
                for off in range(-3, 3):
                    idx_k = max(0, min(n - 1, sc + off))
                    bgr = cv2.cvtColor(_composite_over_backdrop(qa_seam_frames[idx_k], (17, 21, 31)), cv2.COLOR_RGB2BGR)
                    col = (0, 255, 255) if abs(off) <= 1 else (230, 230, 230)
                    cv2.putText(bgr, f"{s_name} f{idx_k:03d}", (6, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.5, col, 1, cv2.LINE_AA)
                    row_tiles.append(bgr)
                rows_s.append(np.hstack(row_tiles))
            cv2.imwrite(str(qa_dir / f"{recipe.slug}_seams.jpg"), np.vstack(rows_s), [cv2.IMWRITE_JPEG_QUALITY, 92])

        if qa_vfi_frames:
            v_tiles = []
            for idx_k in sorted(qa_vfi_frames):
                bgr = cv2.cvtColor(_composite_over_backdrop(qa_vfi_frames[idx_k], (17, 21, 31)), cv2.COLOR_RGB2BGR)
                cv2.putText(bgr, f"60fps f{idx_k:03d}", (6, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (120, 255, 180), 1, cv2.LINE_AA)
                v_tiles.append(bgr)
            grid_v = np.vstack([np.hstack(v_tiles[:4]), np.hstack(v_tiles[4:8])])
            cv2.imwrite(str(qa_dir / f"{recipe.slug}_vfi60_strip.jpg"), grid_v, [cv2.IMWRITE_JPEG_QUALITY, 92])

    dt = time.time() - t0
    tier_names_str = "+".join(t for t, _ in tier_targets)
    print(
        f"[Phase3 Composite] {recipe.key:20s} ({tier_names_str} @ {fps}fps): "
        f"{n}f ({n/fps:.2f}s) scale={fg_scale:.3f} dest=({dest_x},{dest_y}) in {dt:.1f}s",
        flush=True,
    )

    return {
        tier_name: {
            "frame_count": n,
            "fps": fps,
            "dur_sec": n / float(fps),
            "row_strips": list(tier_states[tier_name]["strip_names"]),
        }
        for tier_name, _ in tier_targets
    }


def _build_addon_manifest(
    tier_name: str,
    recipes: list[WideActionRecipe],
    action_stats: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    cfg = TIER_CONFIGS[tier_name]
    w, h = cfg["width"], cfg["height"]
    fps = cfg["fps"]

    atlases: dict[str, Any] = {}
    actions: dict[str, Any] = {}
    form_map: dict[str, list[str]] = {}
    vermilion_res: list[dict[str, Any]] = []
    luoyun_res: list[dict[str, Any]] = []

    for recipe in recipes:
        st = action_stats[recipe.key]
        strips: list[str] = st["row_strips"]
        frame_count = int(st["frame_count"])
        atlases[recipe.atlas_key] = {
            "path": strips[0],
            "cellWidth": w,
            "cellHeight": h,
            "rowStrips": strips,
        }
        actions[recipe.key] = {
            "label": recipe.label,
            "role": "interaction",
            "showInMenu": True,
            "includeInShowcase": True,
            "autoplayWeight": recipe.autoplay_weight,
            "cooldownMs": recipe.cooldown_ms,
            "loop": False,
            "repeatCount": 1,
            "frameCount": frame_count,
            "frameDurations": _fps_durations(frame_count, fps),
            "audio": f"wide_{recipe.slug}.wav",
            "audioVolume": recipe.audio_volume,
            "audioLoop": False,
            "layers": [
                {
                    "atlas": recipe.atlas_key,
                    "row": 0,
                    "startColumn": 0,
                    "anchorX": w // 2,
                    "anchorY": h,
                    "hitTest": True,
                }
            ],
        }
        form_map.setdefault(recipe.form, []).append(recipe.key)
        if recipe.form == "vermilion":
            vermilion_res.append({"action": recipe.key, "weight": recipe.autoplay_weight})
        elif recipe.form == "luoyun":
            luoyun_res.append({"action": recipe.key, "weight": recipe.autoplay_weight})

    form_additions = {fk: {"interactionActions": aks} for fk, aks in form_map.items()}
    trans_additions: dict[str, Any] = {}
    if vermilion_res:
        trans_additions["toVermilion"] = {"residentActions": vermilion_res}
    if luoyun_res:
        trans_additions["toLuoyun"] = {"residentActions": luoyun_res}

    return {
        "schemaVersion": 1,
        "petId": ADDON_PET_ID,
        "addonId": ADDON_ID,
        "displayName": ADDON_DISPLAY_NAME,
        "description": ADDON_DESCRIPTION,
        "category": ADDON_CATEGORY,
        "version": ADDON_VERSION,
        "pixelRatio": cfg["pixel_ratio"],
        "atlases": atlases,
        "actions": actions,
        "formAdditions": form_additions,
        "transformationAdditions": trans_additions,
    }


def _validate_addon_dir(addon_dir: Path, base_pet_dir: Path | None) -> dict[str, Any]:
    raw = read_addon_metadata(addon_dir)
    atlases = _parse_atlases(raw.get("atlases"), addon_dir)
    actions = _parse_actions(raw.get("actions"), addon_dir)
    applied_ok = False
    if base_pet_dir is not None and base_pet_dir.is_dir():
        manifest_path, manifest_data = _read_manifest(base_pet_dir)
        base_def = _load_manifest(manifest_data, manifest_path, is_bundled=False)
        merged = apply_addon_pack(base_def, addon_dir)
        assert ADDON_ID in merged.installed_addons
        applied_ok = True
    return {
        "schema_ok": True,
        "applied_ok": applied_ok,
        "atlases": len(atlases),
        "actions": len(actions),
        "total_strips": sum(len(a.row_strips) for a in atlases),
    }


def _zip_directory(src_dir: Path, dst_zip: Path) -> dict[str, Any]:
    dst_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        for p in sorted(src_dir.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(src_dir).as_posix())
    return {
        "file": dst_zip.name,
        "bytes": dst_zip.stat().st_size,
        "mib": round(dst_zip.stat().st_size / (1024 * 1024), 2),
        "sha256": _sha256_file(dst_zip),
    }


def _run_dry_run_schema(base_pet_dir: Path | None, tiers: list[str]) -> None:
    """Validate addon.json manifest + apply_addon_pack locally with 2-frame synthetic strips."""
    print(f"[DryRun] Validating addon schema for tiers={tiers}, base_pet_dir={base_pet_dir}", flush=True)
    with TemporaryDirectory(prefix="wide-addon-dryrun-") as tmp:
        root = Path(tmp)
        for tier_name in tiers:
            cfg = TIER_CONFIGS[tier_name]
            t_dir = root / tier_name
            t_dir.mkdir(parents=True, exist_ok=True)
            stats: dict[str, dict[str, Any]] = {}
            w, h, cols = cfg["width"], cfg["height"], cfg["cols"]
            # Small valid 2-frame strip (1 row of `cols` cells, visible magenta pixel in cells 0..1)
            strip_img = Image.new("RGBA", (cols * w, h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(strip_img)
            for c_i in range(2):
                draw.rectangle([c_i * w + w // 2 - 4, h // 2 - 4, c_i * w + w // 2 + 4, h // 2 + 4], fill=(220, 140, 255, 255))

            # Minimal valid 48kHz stereo silent WAV header + 0.1s PCM
            wav_bytes = _make_silent_wav_bytes(0.1)

            for recipe in ACTIONS:
                strip_name = f"wide_{recipe.slug}_r000.webp"
                strip_img.save(t_dir / strip_name, format="WEBP", quality=70, method=0)
                (t_dir / f"wide_{recipe.slug}.wav").write_bytes(wav_bytes)
                stats[recipe.key] = {
                    "frame_count": 2,
                    "fps": cfg["fps"],
                    "dur_sec": 2.0 / cfg["fps"],
                    "row_strips": [strip_name],
                }

            manifest = _build_addon_manifest(tier_name, list(ACTIONS), stats)
            (t_dir / "addon.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            res = _validate_addon_dir(t_dir, base_pet_dir)
            print(f"[DryRun] tier={tier_name:8s} PASS: {res}", flush=True)
    print("[DryRun] ALL TIERS PASSED!", flush=True)


def _make_silent_wav_bytes(seconds: float) -> bytes:
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(b"\x00" * (int(48000 * seconds) * 4))
    return buf.getvalue()


def main() -> None:
    parser = argparse.ArgumentParser(description="Build 3-tier wide-canvas addon packs for nangongwan3d.")
    parser.add_argument("--input-root", type=Path, help="Root directory containing <slug>/plan_a/videos_4k/*_4k.mp4")
    parser.add_argument("--override-audio-dir", type=Path, default=None, help="Optional dir containing override WAV files")
    parser.add_argument("--work-dir", type=Path, default=Path("/content/wide_addon_work"))
    parser.add_argument("--output-dir", type=Path, default=Path("/content/wide_addon_out"))
    parser.add_argument("--gimm-root", type=Path, default=Path("/content/GIMM-VFI"))
    parser.add_argument("--tiers", nargs="+", choices=["standard", "hd", "uhd"], default=["standard", "hd", "uhd"])
    parser.add_argument("--actions", nargs="+", choices=list(ACTIONS_BY_KEY), default=list(ACTIONS_BY_KEY))
    parser.add_argument("--vfi-ds", type=float, default=0.5)
    parser.add_argument("--birefnet-batch", type=int, default=0)
    parser.add_argument("--sr-weights", type=Path, default=Path("/content/weights/RealESRGAN_x2plus.pth"))
    parser.add_argument("--no-sr", action="store_true", help="Disable Phase 0.5 RealESRGAN_x2plus 2x SR on <target clips")
    parser.add_argument("--base-pet-dir", type=Path, default=None, help="Optional nangongwan3d base pet dir for apply_addon_pack check")
    parser.add_argument("--cleanup-intermediates", action="store_true")
    parser.add_argument("--dry-run-schema", action="store_true", help="Validate addon.json schema & apply_addon_pack locally without GPU")
    args = parser.parse_args()

    if args.dry_run_schema:
        _run_dry_run_schema(args.base_pet_dir, args.tiers)
        return

    if args.input_root is None:
        parser.error("--input-root is required unless --dry-run-schema is specified")

    t_all = time.time()
    recipes = [ACTIONS_BY_KEY[k] for k in args.actions]
    args.work_dir.mkdir(parents=True, exist_ok=True)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    qa_dir = args.output_dir / "qa"

    # Phase 0.5 + Phase 1: Decode trimmed segments (RealESRGAN_x2plus 2x SR where <target) + per-segment GIMM-VFI-R-P 24->60fps
    seg_index = _run_phase1_decode_and_vfi(
        recipes, args.tiers, args.input_root, args.work_dir, args.gimm_root,
        vfi_ds=args.vfi_ds, sr_weights_path=args.sr_weights, enable_sr=not args.no_sr,
    )

    # Phase 2: BiRefNet_HR-matting FP16 @ native 1152x2048 on deduplicated FG frames
    alpha_map = _run_phase2_birefnet(
        recipes, args.tiers, seg_index, args.work_dir, birefnet_batch=args.birefnet_batch
    )

    # Phase 3: True transparent RGBA streaming composite + rowStrips WebP + Audio + Manifest + ZIPs
    tier_dirs = {t: args.output_dir / f"unpacked_{t}" for t in args.tiers}
    for td in tier_dirs.values():
        if td.exists():
            shutil.rmtree(td)
        td.mkdir(parents=True, exist_ok=True)

    action_stats_by_tier: dict[str, dict[str, Any]] = {t: {} for t in args.tiers}
    targets_24 = [(t, tier_dirs[t]) for t in ("hd", "standard") if t in args.tiers]
    targets_60 = [("uhd", tier_dirs["uhd"])] if "uhd" in args.tiers else []

    for recipe in recipes:
        rec = seg_index[recipe.key]
        dur_ref = 0.0
        if targets_24:
            res24 = _composite_action_stream(
                recipe, rec["bg_24"], rec["fg_24"], alpha_map, 24, targets_24, qa_dir, write_qa=not targets_60
            )
            for t, st in res24.items():
                action_stats_by_tier[t][recipe.key] = st
                dur_ref = st["dur_sec"]
        if targets_60:
            res60 = _composite_action_stream(
                recipe, rec["bg_60"], rec["fg_60"], alpha_map, 60, targets_60, qa_dir, write_qa=True
            )
            for t, st in res60.items():
                action_stats_by_tier[t][recipe.key] = st
                dur_ref = st["dur_sec"]

        # Build ONE master 48kHz stereo WAV per action and copy into each built tier dir
        master_wav = args.work_dir / f"wide_{recipe.slug}.wav"
        _build_action_audio(recipe, args.input_root, args.override_audio_dir, dur_ref, master_wav)
        for t in args.tiers:
            shutil.copyfile(master_wav, tier_dirs[t] / f"wide_{recipe.slug}.wav")

        if args.cleanup_intermediates:
            shutil.rmtree(args.work_dir / "raw_segs" / recipe.slug, ignore_errors=True)
            shutil.rmtree(args.work_dir / "vfi60_segs" / recipe.slug, ignore_errors=True)
            shutil.rmtree(args.work_dir / "fg_alphas" / recipe.slug, ignore_errors=True)

    summary: dict[str, Any] = {"addon_id": ADDON_ID, "pet_id": ADDON_PET_ID, "tiers": {}}
    for t in args.tiers:
        manifest = _build_addon_manifest(t, recipes, action_stats_by_tier[t])
        (tier_dirs[t] / "addon.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        val_res = _validate_addon_dir(tier_dirs[t], args.base_pet_dir)
        zip_info = _zip_directory(tier_dirs[t], args.output_dir / f"{ADDON_PET_ID}-{ADDON_ID}-{t}.zip")
        summary["tiers"][t] = {**val_res, "zip": zip_info}
        print(f"[Tier {t:8s}] VALID={val_res} -> {zip_info['file']} ({zip_info['mib']} MiB)", flush=True)

    if qa_dir.is_dir():
        summary["qa_zip"] = _zip_directory(qa_dir, args.output_dir / f"{ADDON_ID}-qa.zip")

    summary["elapsed_min"] = round((time.time() - t_all) / 60.0, 2)
    manifest_out = args.output_dir / "manifest.sha256.json"
    manifest_out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n================ ALL DONE ({ADDON_ID}) in {summary['elapsed_min']} min ================", flush=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
