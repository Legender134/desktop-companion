"""Unified Google Colab L4/A100/G4 60 FPS AI-SR + GIMM-VFI-R-P + BiRefNet_HR-matting + Multi-Tier Pack Builder.

Runs in 4 serialized GPU/CPU phases so VRAM & SSD stay bounded:
  Phase 0.5: RealESRGAN_x2plus (FP16 standalone RRDBNet, zero basicsr dependency) on all source videos < sr_min_height
             (e.g. 720p/1080p clips -> 2x AI super-resolution -> Lanczos resampling to 2048p/2160p).
  Phase 1: GIMM-VFI-R-P (FP16, ds_factor=0.5) 24 FPS -> 60 FPS continuous interpolation on 2048p/2160p studio plates.
  Phase 2: BiRefNet_HR-matting (FP16, 2048x1152, batched on A100/G4) in-process GPU matting + 8-thread CPU optical FX rescue.
  Phase 3: FrameAligner + pack_and_verify for all requested tiers (standard / hd 24fps / uhd 60fps),
           generating rowStrips-sharded WebP atlases, synced 48 kHz action audio, dual-backdrop QA sheets,
           60fps VFI motion strips, 1:1 native-pixel detail crops, and clean distribution ZIP archives.
"""

from __future__ import annotations

import argparse
from bisect import bisect_left
from concurrent.futures import Future, ThreadPoolExecutor
import copy
from dataclasses import asdict
import gc
from hashlib import file_digest, sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from typing import Any
import zipfile

import cv2
import numpy as np
from PIL import Image, ImageDraw
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.build_hd_packs import (
    HD_PROFILES, STANDARD_PROFILES, TIER_PROFILES, UHD_PROFILES, _expand_sample_frames,
    _frame_boundaries, _require_pack_qa, _rescale_events, _sixty_fps_durations, _write_hd_archive,
    package_hd_zip,
)
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.music_pack import load_music_pack
from shiyi_desktop_pet.voice_pack import load_voice_pack, load_voice_pack_for_actions
from tools.pet_pipeline.align import (
    AlignedAction,
    DiskFrameSequence,
    FrameAligner,
    align_overlay_action,
    feather_effect_edges,
    fit_end_pose,
)
from tools.pet_pipeline.matting import (
    compose_birefnet_matte,
    extract_additive_black,
    recover_exterior_light_cached,
    recover_luminous_trails_from_plate,
    sample_corner_bg,
)
from tools.pet_pipeline.pack_and_qa import pack_and_verify
from tools.pet_pipeline.spec import ActionSpec, EndPoseFit, PetSpec, load_spec
from tools.pet_pipeline.video_extract import probe_video


def _target_birefnet_size(width: int, height: int) -> tuple[int, int]:
    scale = 2048 / max(width, height)
    target_h = max(32, round(height * scale / 32) * 32)
    target_w = max(32, round(width * scale / 32) * 32)
    return target_h, target_w


_REALESRGAN_URLS = (
    "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.1/RealESRGAN_x2plus.pth",
    "https://huggingface.co/spaces/anandh-s/upscaler/resolve/main/RealESRGAN_x2plus.pth",
)
_REALESRGAN_SIZE = 67_061_725
_REALESRGAN_SHA256 = "49fafd45f8fd7aa8d31ab2a22d14d91b536c34494a5cfe31eb5d89c2fa266abb"


def _verify_realesrgan_weights(weights) -> None:
    size = os.fstat(weights.fileno()).st_size
    if size != _REALESRGAN_SIZE:
        raise ValueError(f"RealESRGAN weights {weights.name}: expected {_REALESRGAN_SIZE} bytes, got {size}")
    digest = file_digest(weights, "sha256").hexdigest()
    if digest != _REALESRGAN_SHA256:
        raise ValueError(f"RealESRGAN weights {weights.name}: SHA-256 mismatch ({digest})")
    weights.seek(0)


def _build_rrdbnet_x2():
    """Standalone PyTorch RRDBNet(scale=2) matching official RealESRGAN_x2plus.pth (4x faster than x4plus, 0 basicsr deps)."""
    import torch
    import torch.nn as nn
    import torch.nn.functional as F

    class ResidualDenseBlock(nn.Module):
        def __init__(self, num_feat: int = 64, num_grow_ch: int = 32):
            super().__init__()
            self.conv1 = nn.Conv2d(num_feat, num_grow_ch, 3, 1, 1)
            self.conv2 = nn.Conv2d(num_feat + num_grow_ch, num_grow_ch, 3, 1, 1)
            self.conv3 = nn.Conv2d(num_feat + 2 * num_grow_ch, num_grow_ch, 3, 1, 1)
            self.conv4 = nn.Conv2d(num_feat + 3 * num_grow_ch, num_grow_ch, 3, 1, 1)
            self.conv5 = nn.Conv2d(num_feat + 4 * num_grow_ch, num_feat, 3, 1, 1)
            self.lrelu = nn.LeakyReLU(negative_slope=0.2, inplace=True)

        def forward(self, x):
            x1 = self.lrelu(self.conv1(x))
            x2 = self.lrelu(self.conv2(torch.cat((x, x1), 1)))
            x3 = self.lrelu(self.conv3(torch.cat((x, x1, x2), 1)))
            x4 = self.lrelu(self.conv4(torch.cat((x, x1, x2, x3), 1)))
            x5 = self.conv5(torch.cat((x, x1, x2, x3, x4), 1))
            return x5 * 0.2 + x

    class RRDB(nn.Module):
        def __init__(self, num_feat: int = 64, num_grow_ch: int = 32):
            super().__init__()
            self.rdb1 = ResidualDenseBlock(num_feat, num_grow_ch)
            self.rdb2 = ResidualDenseBlock(num_feat, num_grow_ch)
            self.rdb3 = ResidualDenseBlock(num_feat, num_grow_ch)

        def forward(self, x):
            out = self.rdb1(x)
            out = self.rdb2(out)
            out = self.rdb3(out)
            return out * 0.2 + x

    class RRDBNetX2(nn.Module):
        def __init__(self, num_in_ch: int = 3, num_out_ch: int = 3, num_feat: int = 64, num_block: int = 23, num_grow_ch: int = 32):
            super().__init__()
            self.scale = 2
            self.conv_first = nn.Conv2d(num_in_ch * 4, num_feat, 3, 1, 1)
            self.body = nn.Sequential(*[RRDB(num_feat, num_grow_ch) for _ in range(num_block)])
            self.conv_body = nn.Conv2d(num_feat, num_feat, 3, 1, 1)
            self.conv_up1 = nn.Conv2d(num_feat, num_feat, 3, 1, 1)
            self.conv_up2 = nn.Conv2d(num_feat, num_feat, 3, 1, 1)
            self.conv_hr = nn.Conv2d(num_feat, num_feat, 3, 1, 1)
            self.conv_last = nn.Conv2d(num_feat, num_out_ch, 3, 1, 1)
            self.lrelu = nn.LeakyReLU(negative_slope=0.2, inplace=True)

        def forward(self, x):
            feat = F.pixel_unshuffle(x, 2)
            feat = self.conv_first(feat)
            body_feat = self.conv_body(self.body(feat))
            feat = feat + body_feat
            feat = self.lrelu(self.conv_up1(F.interpolate(feat, scale_factor=2, mode="nearest")))
            feat = self.lrelu(self.conv_up2(F.interpolate(feat, scale_factor=2, mode="nearest")))
            return self.conv_last(self.lrelu(self.conv_hr(feat)))

    return RRDBNetX2()


def _load_realesrgan_x2plus(weights_path: Path):
    import urllib.request
    import torch

    weights_path.parent.mkdir(parents=True, exist_ok=True)
    if not weights_path.is_file():
        last_err: Exception | None = None
        for url in _REALESRGAN_URLS:
            try:
                print(f"[Phase0.5 SR] Downloading RealESRGAN_x2plus.pth from {url}...", flush=True)
                with TemporaryDirectory(prefix=".realesrgan-", dir=weights_path.parent) as temp_dir:
                    tmp = Path(temp_dir) / weights_path.name
                    urllib.request.urlretrieve(url, str(tmp))
                    with tmp.open("rb") as weights:
                        _verify_realesrgan_weights(weights)
                    tmp.replace(weights_path)
                break
            except Exception as exc:
                last_err = exc
        else:
            raise RuntimeError(f"Failed to download RealESRGAN_x2plus.pth: {last_err}")

    with weights_path.open("rb") as weights:
        _verify_realesrgan_weights(weights)
        ckpt = torch.load(weights, map_location="cpu", weights_only=True)
    model = _build_rrdbnet_x2()
    state = ckpt.get("params_ema") or ckpt.get("params") or ckpt
    model.load_state_dict(state, strict=True)
    torch.backends.cudnn.benchmark = True
    return model.to("cuda", dtype=torch.float16).eval()


def _upscale_batch_realesrgan(
    model,
    bgr_list: list[np.ndarray],
    *,
    target_height: int,
    tile_size: int = 640,
    tile_pad: int = 24,
) -> list[np.ndarray]:
    """Run batched FP16 RealESRGAN_x2plus (full-frame on 720p/1080p, tiled fallback on OOM) -> Lanczos target_height."""
    import torch
    import torch.nn.functional as F

    if not bgr_list:
        return []
    h, w = bgr_list[0].shape[:2]
    pad_h = h % 2
    pad_w = w % 2
    scale = 2
    tensors = []
    for bgr in bgr_list:
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        t = torch.from_numpy(rgb).permute(2, 0, 1)
        tensors.append(t)
    inp = torch.stack(tensors, dim=0).to("cuda", dtype=torch.float16).div_(255.0)
    if pad_h or pad_w:
        inp = F.pad(inp, (0, pad_w, 0, pad_h), mode="reflect")

    def _run_tiled(single: torch.Tensor) -> torch.Tensor:
        _, _, sh, sw = single.shape
        out_t = torch.empty((1, 3, sh * scale, sw * scale), dtype=torch.float16, device="cuda")
        tiles_x = math.ceil(sw / tile_size)
        tiles_y = math.ceil(sh / tile_size)
        for ty in range(tiles_y):
            for tx in range(tiles_x):
                ofs_x, ofs_y = tx * tile_size, ty * tile_size
                in_x0, in_y0 = max(ofs_x - tile_pad, 0), max(ofs_y - tile_pad, 0)
                in_x1, in_y1 = min(ofs_x + tile_size + tile_pad, sw), min(ofs_y + tile_size + tile_pad, sh)
                # Ensure even tile dimensions for pixel_unshuffle(2)
                if (in_x1 - in_x0) % 2:
                    in_x1 = min(sw, in_x1 + 1) if in_x1 < sw else max(0, in_x0 - 1)
                if (in_y1 - in_y0) % 2:
                    in_y1 = min(sh, in_y1 + 1) if in_y1 < sh else max(0, in_y0 - 1)
                pred = model(single[:, :, in_y0:in_y1, in_x0:in_x1]).clamp_(0.0, 1.0)
                out_x0, out_y0 = ofs_x * scale, ofs_y * scale
                out_x1, out_y1 = min(ofs_x + tile_size, sw) * scale, min(ofs_y + tile_size, sh) * scale
                crop_x0, crop_y0 = (ofs_x - in_x0) * scale, (ofs_y - in_y0) * scale
                out_t[:, :, out_y0:out_y1, out_x0:out_x1] = pred[
                    :, :, crop_y0:crop_y0 + (out_y1 - out_y0), crop_x0:crop_x0 + (out_x1 - out_x0)
                ]
        return out_t

    try:
        with torch.inference_mode():
            out_batch = model(inp).clamp_(0.0, 1.0)
    except torch.cuda.OutOfMemoryError:
        torch.cuda.empty_cache()
        if len(bgr_list) > 1:
            del inp
            return [r for bgr in bgr_list for r in _upscale_batch_realesrgan(model, [bgr], target_height=target_height, tile_size=tile_size, tile_pad=tile_pad)]
        with torch.inference_mode():
            out_batch = _run_tiled(inp)

    if pad_h or pad_w:
        out_batch = out_batch[:, :, : h * scale, : w * scale]
    up_rgbs = out_batch.mul(255.0).round().byte().permute(0, 2, 3, 1).cpu().numpy()
    del inp, out_batch
    results: list[np.ndarray] = []
    for up_rgb in up_rgbs:
        up_bgr = cv2.cvtColor(up_rgb, cv2.COLOR_RGB2BGR)
        if target_height > 0 and up_bgr.shape[0] != target_height:
            new_h = int(target_height)
            new_w = max(2, round(w * (new_h / h) / 2) * 2)
            up_bgr = cv2.resize(up_bgr, (new_w, new_h), interpolation=cv2.INTER_LANCZOS4)
        results.append(up_bgr)
    return results


def _effective_action_max_height(
    act: ActionSpec,
    raw_spec_data: dict[str, Any],
    pet_id: str,
    tiers: list[str],
    max_height: int,
) -> int:
    """Keep tall wide-cell actions (e.g. Songyu bellSoundDome 1728x2432) at native 2160p+."""
    if "uhd" in tiers and act.cell_size is not None:
        base_ratio = float(raw_spec_data.get("atlas", {}).get("pixel_ratio", 1.0) or 1.0)
        uhd_ratio = float(UHD_PROFILES[pet_id]["pixel_ratio"])
        scaled_h = round(act.cell_size[1] * (uhd_ratio / base_ratio))
        if scaled_h > max_height:
            return max(max_height, 2160)
    return max_height


def _fingerprint(value: Any) -> str:
    # Normalize YAML mapping keys the same way as the saved JSON plans.
    normalized = json.loads(json.dumps(value, default=str))
    return sha256(json.dumps(normalized, sort_keys=True).encode()).hexdigest()


def _read_cache_record(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _phase1_source_key(
    act: ActionSpec,
    raw_spec_data: dict[str, Any],
    pet_id: str,
    tiers: list[str],
    effective_height: int,
    vfi_ds: float,
    sr_min_height: int,
) -> str:
    info = act.video.stat()
    profiles = {
        tier: {key: TIER_PROFILES[tier][pet_id][key] for key in ("target_frame_ms", "fps", "max_frames_per_action")}
        for tier in tiers
    }
    inputs = [
        "phase1-v4", str(act.video), info.st_size, info.st_mtime_ns, raw_spec_data["actions"][act.name],
        raw_spec_data.get("form_transition_effect"), profiles, effective_height, vfi_ds,
        sr_min_height, _REALESRGAN_SHA256 if sr_min_height > 0 else None,
    ]
    if any(TIER_PROFILES[tier][pet_id].get("use_vfi_planner") for tier in tiers):
        inputs.append("vfi-planner-v2")
    return _fingerprint(inputs)


def _matching_action_plan(action_plans: dict, name: str, source_key: str, tiers: list[str]) -> dict | None:
    plan = action_plans.get(name)
    if (isinstance(plan, dict) and plan.get("source_key") == source_key
            and isinstance(plan.get("tiers"), dict) and set(plan["tiers"]) == set(tiers)
            and type(plan.get("pool_count")) is int and plan["pool_count"] > 0):
        return plan
    return None


def _cached_vfi_frames(directory: Path, plan: dict) -> bool:
    marker = _read_cache_record(directory / "_done.json")
    return marker.get("fingerprint") == _fingerprint(plan) and all(
        (directory / f"f_{index:04d}.png").is_file() for index in range(plan["pool_count"])
    )


def _phase2_fingerprint(
    base_spec: PetSpec,
    birefnet_batch: int,
    *,
    plan: dict | None = None,
    action: ActionSpec | None = None,
    reference: Path | None = None,
) -> str:
    asset = action.glow_subject_mask if action is not None else reference
    asset_key = None
    if asset is not None:
        with asset.open("rb") as stream:
            asset_key = [str(asset), file_digest(stream, "sha256").hexdigest()]
    return _fingerprint([
        "phase2-v2", "ZhengPeng7/BiRefNet_HR-matting", asdict(base_spec.matting), birefnet_batch,
        plan, asset_key,
    ])


def _cached_matted_frames(directory: Path, plan: dict, fingerprint: str) -> list[Path] | None:
    if _read_cache_record(directory / "_done.json").get("fingerprint") != fingerprint:
        return None
    paths = [directory / f"m_{index:04d}.png" for index in range(plan["pool_count"])]
    return paths if all(path.is_file() for path in paths) else None


def _run_phase05_super_res(
    pet_id: str,
    base_spec: PetSpec,
    raw_spec_data: dict[str, Any],
    tiers: list[str],
    work_dir: Path,
    *,
    max_height: int,
    sr_min_height: int,
    sr_weights_path: Path,
    vfi_ds: float = 0.5,
    birefnet_batch: int = 0,
) -> dict[str, Path]:
    """Run RealESRGAN_x2plus FP16 on source videos below sr_min_height."""
    sr_dirs: dict[str, Path] = {}
    if sr_min_height <= 0:
        return sr_dirs

    direct_actions = [act for act in base_spec.actions if act.video is not None]
    sr_jobs: list[tuple[ActionSpec, int, int, int]] = []
    for act in direct_actions:
        info = probe_video(act.video)
        vid_w, vid_h = int(info.get("width", 0)), int(info.get("height", 0))
        if 0 < vid_h < sr_min_height:
            eff_h = _effective_action_max_height(act, raw_spec_data, pet_id, tiers, max_height)
            sr_jobs.append((act, vid_w, vid_h, eff_h))

    if not sr_jobs:
        print(f"[Phase0.5 SR] All {len(direct_actions)} videos are >= {sr_min_height}p; skipping AI SR.", flush=True)
        return sr_dirs

    import torch

    action_plans = _read_cache_record(work_dir / "action_plans.json")
    sr_root = work_dir / "sr_raw"
    sr_root.mkdir(parents=True, exist_ok=True)
    sr_model = None
    io_pool = ThreadPoolExecutor(max_workers=6)
    t_phase = time.time()
    print(
        f"[Phase0.5 SR] {len(sr_jobs)}/{len(direct_actions)} videos < {sr_min_height}p queued for RealESRGAN_x2plus FP16 -> {max_height}p!",
        flush=True,
    )

    try:
        vram_gb = torch.cuda.get_device_properties(0).total_memory / 1e9 if torch.cuda.is_available() else 0.0
        for idx, (act, vid_w, vid_h, eff_h) in enumerate(sr_jobs, start=1):
            act_sr_dir = sr_root / act.name
            source_key = _phase1_source_key(act, raw_spec_data, pet_id, tiers, eff_h, vfi_ds, sr_min_height)
            plan = _matching_action_plan(action_plans, act.name, source_key, tiers)
            if plan is not None:
                if (_cached_vfi_frames(work_dir / "vfi_rgb" / act.name, plan)
                        or _cached_matted_frames(
                            work_dir / "matted" / act.name, plan,
                            _phase2_fingerprint(base_spec, birefnet_batch, plan=plan, action=act),
                        )):
                    sr_dirs[act.name] = act_sr_dir
                    print(f"[Phase0.5 SR {idx:02d}/{len(sr_jobs)}] {act.name}: SKIP (downstream VFI/matting current)", flush=True)
                    continue
            done_marker = act_sr_dir / "_done.json"
            vstat = act.video.stat()
            sr_key = _fingerprint([
                "phase05-v2", str(act.video), vstat.st_size, vstat.st_mtime_ns,
                act.trim_start_sec, act.trim_end_sec, eff_h, _REALESRGAN_SHA256,
            ])
            if done_marker.is_file():
                try:
                    meta = json.loads(done_marker.read_text(encoding="utf-8"))
                    if meta.get("sr_key") == sr_key and meta.get("count", 0) > 0:
                        if all((act_sr_dir / f"raw_{i+1:05d}.png").is_file() for i in range(meta["count"])):
                            sr_dirs[act.name] = act_sr_dir
                            print(f"[Phase0.5 SR {idx:02d}/{len(sr_jobs)}] {act.name}: CACHED ({meta['count']} frames @ {eff_h}p)", flush=True)
                            continue
                except Exception:
                    pass

            t0 = time.time()
            tmp_raw = work_dir / "_tmp_sr_in" / act.name
            if tmp_raw.exists():
                shutil.rmtree(tmp_raw)
            raw_paths = _extract_raw_24fps(
                act.video,
                tmp_raw,
                trim_start_sec=act.trim_start_sec,
                trim_end_sec=act.trim_end_sec,
                max_height=0,  # Keep native 720p/1080p for exact 2x AI SR
            )
            if sr_model is None:
                sr_model = _load_realesrgan_x2plus(sr_weights_path)

            if act_sr_dir.exists():
                shutil.rmtree(act_sr_dir)
            act_sr_dir.mkdir(parents=True, exist_ok=True)

            def _save_png(arr: np.ndarray, dst: Path) -> None:
                if not cv2.imwrite(str(dst), arr, [cv2.IMWRITE_PNG_COMPRESSION, 1]):
                    raise OSError(f"Failed saving SR frame {dst}")

            sr_bs = 2 if (vram_gb >= 18.0 and vid_h <= 1440) else 1
            futures: list[Future] = []
            for start_i in range(0, len(raw_paths), sr_bs):
                chunk_paths = raw_paths[start_i:start_i + sr_bs]
                bgrs = [cv2.imread(str(p), cv2.IMREAD_COLOR) for p in chunk_paths]
                ups = _upscale_batch_realesrgan(sr_model, bgrs, target_height=eff_h)
                for p, up_bgr in zip(chunk_paths, ups):
                    futures.append(io_pool.submit(_save_png, up_bgr, act_sr_dir / p.name))
                while len(futures) >= 12:
                    futures.pop(0).result()
            for fut in futures:
                fut.result()

            shutil.rmtree(tmp_raw, ignore_errors=True)
            done_marker.write_text(
                json.dumps({"sr_key": sr_key, "count": len(raw_paths), "src": f"{vid_w}x{vid_h}", "target_h": eff_h}),
                encoding="utf-8",
            )
            sr_dirs[act.name] = act_sr_dir
            dt = time.time() - t0
            elapsed = time.time() - t_phase
            eta = (elapsed / idx) * (len(sr_jobs) - idx)
            print(
                f"[Phase0.5 SR {idx:02d}/{len(sr_jobs)}] {act.name:20s}: {vid_w}x{vid_h} -> {eff_h}p "
                f"({len(raw_paths):3d}f in {dt:5.1f}s, {len(raw_paths)/max(dt,0.1):.1f} f/s) | elapsed={elapsed/60:.1f}m ETA={eta/60:.1f}m",
                flush=True,
            )
    finally:
        io_pool.shutdown(wait=True)
        if sr_model is not None:
            del sr_model
        gc.collect()
        torch.cuda.empty_cache()

    print(f"[Phase0.5 SR] COMPLETE in {(time.time() - t_phase)/60:.1f} min!", flush=True)
    return sr_dirs


def _patch_gimm_vfi(gimm_root: Path) -> None:
    """Ensure Python 3.13 dataclasses and CuPy 13+/14+ compatibility in GIMM-VFI."""
    for py_path in (gimm_root / "src").rglob("*.py"):
        text = py_path.read_text(encoding="utf-8", errors="ignore")
        if "@dataclass" in text:
            if (
                "from dataclasses import dataclass" in text
                and "field" not in text.split("from dataclasses import", 1)[1].splitlines()[0]
            ):
                text = text.replace(
                    "from dataclasses import dataclass",
                    "from dataclasses import dataclass, field",
                )
            new_text = re.sub(
                r"(:\s*[A-Za-z0-9_\[\], ]+\s*=\s*)([A-Z][A-Za-z0-9_]*\(\))",
                r"\1field(default_factory=\2)",
                text,
            )
            new_text = re.sub(
                r"field\(default_factory=([A-Z][A-Za-z0-9_]*)\(\)\)",
                r"field(default_factory=\1)",
                new_text,
            )
            if new_text != text:
                py_path.write_text(new_text, encoding="utf-8")


def _extract_raw_24fps(
    video_path: Path,
    raw_dir: Path,
    *,
    trim_start_sec: float,
    trim_end_sec: float,
    max_height: int,
) -> list[Path]:
    raw_dir.mkdir(parents=True, exist_ok=True)
    existing = sorted(raw_dir.glob("raw_*.png"))
    if existing:
        return existing

    info = probe_video(video_path)
    duration = info["duration"]
    start = max(0.0, trim_start_sec)
    end = max(start + 0.1, duration - max(0.0, trim_end_sec)) if duration > 0 else 0.0

    cmd = ["ffmpeg", "-y", "-v", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(video_path)]
    if end > start:
        cmd += ["-t", f"{end - start:.3f}"]
    if max_height > 0 and info.get("height", 0) > max_height:
        cmd += ["-vf", f"scale=-2:{int(max_height)}:flags=lanczos"]
    cmd += ["-vsync", "0", str(raw_dir / "raw_%05d.png")]
    subprocess.run(cmd, check=True)
    paths = sorted(raw_dir.glob("raw_*.png"))
    if not paths:
        raise RuntimeError(f"ffmpeg extracted 0 frames from {video_path}")
    return paths


def _expand_continuous_sample_frames(
    sample_frames: list[int], old_ms: int, target_ms: int, max_frames: int
) -> tuple[list[float], int]:
    """Densify explicit sample_frames to continuous float positions while keeping every original anchor."""
    if len(sample_frames) < 2 or old_ms <= target_ms:
        return [float(v) for v in sample_frames], old_ms
    orig = [float(v) for v in sample_frames]
    total_ms = len(orig) * old_ms
    desired = min(max_frames, max(len(orig), round(total_ms / target_ms)))
    if desired <= len(orig):
        return orig, old_ms
    extra = desired - len(orig)
    gaps = [max(0.0, orig[i + 1] - orig[i]) for i in range(len(orig) - 1)]
    total_gap = sum(gaps)
    if total_gap <= 0:
        return orig, old_ms

    alloc = [0] * len(gaps)
    rem: list[tuple[float, int]] = []
    for i, g in enumerate(gaps):
        exact = extra * (g / total_gap)
        take = int(math.floor(exact))
        alloc[i] = take
        rem.append((exact - take, i))
    left = extra - sum(alloc)
    for _, i in sorted(rem, reverse=True):
        if left <= 0:
            break
        alloc[i] += 1
        left -= 1

    out: list[float] = [orig[0]]
    for i, count in enumerate(alloc):
        a, b = orig[i], orig[i + 1]
        for k in range(1, count + 1):
            out.append(a + (b - a) * (k / (count + 1)))
        out.append(b)
    new_ms = max(16, round(total_ms / len(out)))
    return out, new_ms


def _even_durations(count: int, total_ms: int) -> list[int]:
    edges = _frame_boundaries(count, total_ms)
    return [end - start for start, end in zip(edges, edges[1:])]


def _plan_action_tiers(
    pet_id: str,
    act_dict: dict[str, Any],
    n_raw: int,
    tiers: list[str],
    *,
    swap_frame: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute exact target frame counts, timings, and continuous source positions per tier."""
    old_fc = int(act_dict.get("frame_count", 16))
    old_ms = act_dict.get("frame_ms", 120)
    old_durs = act_dict.get("frame_durations")
    old_samples = act_dict.get("sample_frames")
    loop_close = bool(act_dict.get("loop_close", True))
    has_pose_fit = act_dict.get("end_pose_fit") is not None or act_dict.get("start_pose_fit") is not None

    # A uniform clock expressed in whole milliseconds (e.g. 42/41/42 at
    # 24 fps) must be resampled as one interval. Subdividing each rounded
    # frame independently would turn a 234-frame reveal into 624 frames.
    exact_clock = HD_PROFILES.get(pet_id, {}).get("use_vfi_planner", False)
    uniform_ms = None
    if exact_clock and old_durs and not old_samples and not has_pose_fit:
        total = sum(old_durs)
        if list(old_durs) == _even_durations(old_fc, total):
            uniform_ms = total

    if old_samples and (min(old_samples) < 0 or max(old_samples) >= n_raw):
        raise ValueError("sample_frames outside trimmed source frames")
    plans: dict[str, dict[str, Any]] = {}

    # 1) Standard tier, retaining authored timing for custom and pose-fit actions.
    if "standard" in tiers:
        std_prof = STANDARD_PROFILES[pet_id]
        if old_samples:
            anchors = [float(s) for s in old_samples]
        else:
            idx = np.linspace(0, n_raw - 1, old_fc, endpoint=not (loop_close and n_raw > old_fc))
            anchors = [float(round(x)) for x in idx]
        std_ms = int(old_ms or std_prof["target_frame_ms"]) if old_durs is None else None
        std_durs = list(old_durs) if old_durs is not None else None
        kept = list(range(old_fc))
        if (std_ms is not None or uniform_ms is not None) and not has_pose_fit:
            total_ms = uniform_ms if uniform_ms is not None else old_fc * std_ms
            is_burst = act_dict.get("role") == "burstMove"
            min_count = 3 if is_burst else 1
            target_count = min(old_fc, int(std_prof["max_frames_per_action"]),
                               max(min_count, round(total_ms / std_prof["target_frame_ms"])))
            if target_count < old_fc:
                # Keep travel/form events attached to their original image and preserve the end pose.
                required = {0}
                if not loop_close or is_burst:
                    required.add(old_fc - 1)
                for frame in (act_dict.get("travel_start_frame"), act_dict.get("travel_end_frame"), swap_frame):
                    if frame is not None:
                        required.add(frame)
                target_count = max(target_count, len(required))
                selected = set(round(x) for x in np.linspace(0, old_fc - 1, target_count))
                for frame in sorted(required - selected):
                    selected.remove(min(selected - required, key=lambda index: abs(index - frame)))
                    selected.add(frame)
                kept = sorted(selected)
                duration, remainder = divmod(total_ms, len(kept))
                if remainder:
                    std_durs = (_even_durations(len(kept), total_ms) if exact_clock else
                                [duration + (index < remainder) for index in range(len(kept))])
                    std_ms = None
                else:
                    std_ms = duration
                    std_durs = None
        plans["standard"] = {
            "frame_count": len(kept),
            "frame_ms": std_ms,
            "frame_durations": std_durs,
            "positions": [anchors[index] for index in kept],
            "travel_start_frame": act_dict.get("travel_start_frame"),
            "travel_end_frame": act_dict.get("travel_end_frame"),
        }

    # 2) HD 24 FPS tier (matches tools/build_hd_packs.py HD_PROFILES)
    if "hd" in tiers:
        hd_prof = HD_PROFILES[pet_id]
        hd_target_ms = int(hd_prof["target_frame_ms"])
        hd_max_fc = int(hd_prof["max_frames_per_action"])
        if old_durs is not None:
            idx = np.linspace(0, n_raw - 1, old_fc, endpoint=not (loop_close and n_raw > old_fc))
            hd_pos = [float(min(int(s), n_raw - 1)) for s in old_samples] if old_samples else [float(round(x)) for x in idx]
            plans["hd"] = {
                "frame_count": len(hd_pos),
                "frame_ms": None,
                "frame_durations": list(old_durs),
                "positions": hd_pos,
                "travel_start_frame": act_dict.get("travel_start_frame"),
                "travel_end_frame": act_dict.get("travel_end_frame"),
            }
        elif has_pose_fit or old_ms is None or int(old_ms) <= hd_target_ms + 4:
            idx = np.linspace(0, n_raw - 1, old_fc, endpoint=not (loop_close and n_raw > old_fc))
            hd_pos = [float(min(int(s), n_raw - 1)) for s in old_samples] if old_samples else [float(round(x)) for x in idx]
            plans["hd"] = {
                "frame_count": len(hd_pos),
                "frame_ms": int(old_ms or hd_target_ms),
                "frame_durations": None,
                "positions": hd_pos,
                "travel_start_frame": act_dict.get("travel_start_frame"),
                "travel_end_frame": act_dict.get("travel_end_frame"),
            }
        elif old_samples:
            new_s, new_ms = _expand_sample_frames(list(old_samples), int(old_ms), hd_target_ms, hd_max_fc)
            hd_pos = [float(min(int(s), n_raw - 1)) for s in new_s]
            plans["hd"] = {
                "frame_count": len(hd_pos),
                "frame_ms": new_ms,
                "frame_durations": None,
                "positions": hd_pos,
                "travel_start_frame": act_dict.get("travel_start_frame"),
                "travel_end_frame": act_dict.get("travel_end_frame"),
            }
        else:
            total_ms = old_fc * int(old_ms)
            desired_fc = round(total_ms * hd_prof["fps"] / 1000) if exact_clock else round(total_ms / hd_target_ms)
            new_fc = max(old_fc, min(hd_max_fc, n_raw, desired_fc))
            new_ms = max(16, round(total_ms / new_fc))
            hd_durs = None
            if exact_clock and total_ms != new_ms * new_fc:
                hd_durs = _even_durations(new_fc, total_ms)
            idx = np.linspace(0, n_raw - 1, new_fc, endpoint=not (loop_close and n_raw > new_fc))
            hd_pos = [float(round(x)) for x in idx]
            plans["hd"] = {
                "frame_count": new_fc,
                "frame_ms": None if hd_durs else new_ms,
                "frame_durations": hd_durs,
                "positions": hd_pos,
                "travel_start_frame": act_dict.get("travel_start_frame"),
                "travel_end_frame": act_dict.get("travel_end_frame"),
            }

    # 3) UHD 60 FPS tier (GIMM-VFI-R-P continuous interpolation, frameMs=16/17)
    if "uhd" in tiers:
        uhd_prof = UHD_PROFILES[pet_id]
        uhd_target_ms = 1000 / uhd_prof["fps"]
        uhd_max_fc = int(uhd_prof["max_frames_per_action"])
        if has_pose_fit:
            idx = np.linspace(0, n_raw - 1, old_fc, endpoint=not (loop_close and n_raw > old_fc))
            uhd_pos = [float(min(int(s), n_raw - 1)) for s in old_samples] if old_samples else [float(round(x)) for x in idx]
            plans["uhd"] = {
                "frame_count": len(uhd_pos),
                "frame_ms": None if old_durs else int(old_ms),
                "frame_durations": old_durs,
                "positions": uhd_pos,
                "travel_start_frame": act_dict.get("travel_start_frame"),
                "travel_end_frame": act_dict.get("travel_end_frame"),
            }
        elif old_durs is not None and uniform_ms is None:
            # Subdivide burstMove / variable-duration frames cleanly to true ~60 FPS (~16-17ms per frame)
            new_durs: list[int] = []
            sub_counts: list[int] = []
            for d in old_durs:
                d_int = int(d)
                if d_int >= 32:
                    k = max(2, round(d_int / uhd_target_ms))
                    base_d, rem_d = divmod(d_int, k)
                    sub_counts.append(k)
                    for j in range(k):
                        new_durs.append(max(16, base_d + (1 if j < rem_d else 0)))
                else:
                    sub_counts.append(1)
                    new_durs.append(max(16, d_int))
            new_fc = len(new_durs)
            anchors = old_samples or [
                round(value) for value in np.linspace(0, n_raw - 1, old_fc, endpoint=not (loop_close and n_raw > old_fc))
            ]
            uhd_pos = []
            for index, (anchor, k) in enumerate(zip(anchors, sub_counts)):
                following = anchors[index + 1] if index + 1 < old_fc else n_raw - 1
                for j in range(k):
                    uhd_pos.append(float(anchor) + (float(following) - float(anchor)) * (j / k))
            plans["uhd"] = {
                "frame_count": new_fc,
                "frame_ms": None,
                "frame_durations": new_durs,
                "positions": uhd_pos,
                "travel_start_frame": act_dict.get("travel_start_frame"),
                "travel_end_frame": act_dict.get("travel_end_frame"),
            }
        elif old_samples:
            uhd_pos, new_ms = _expand_continuous_sample_frames(
                list(old_samples), int(old_ms or 100), uhd_target_ms, uhd_max_fc
            )
            uhd_pos = [min(p, float(n_raw - 1)) for p in uhd_pos]
            plans["uhd"] = {
                "frame_count": len(uhd_pos),
                "frame_ms": new_ms,
                "frame_durations": None,
                "positions": uhd_pos,
                "travel_start_frame": act_dict.get("travel_start_frame"),
                "travel_end_frame": act_dict.get("travel_end_frame"),
            }
        else:
            old_ms_int = int(old_ms or 42)
            total_ms = uniform_ms if uniform_ms is not None else old_fc * old_ms_int
            desired_fc = round(total_ms / uhd_target_ms)
            new_fc = max(old_fc, min(uhd_max_fc, desired_fc))
            new_ms = max(16, round(total_ms / new_fc))
            if new_fc <= n_raw:
                uhd_pos = [
                    float(round(x))
                    for x in np.linspace(0.0, float(n_raw - 1), new_fc, endpoint=not (loop_close and n_raw > new_fc))
                ]
            else:
                uhd_pos = [float(x) for x in np.linspace(0, n_raw - 1, new_fc, endpoint=not loop_close)]
            plans["uhd"] = {
                "frame_count": new_fc,
                "frame_ms": new_ms,
                "frame_durations": None,
                "positions": uhd_pos,
                "travel_start_frame": act_dict.get("travel_start_frame"),
                "travel_end_frame": act_dict.get("travel_end_frame"),
            }

    for tier, plan in plans.items():
        count = plan["frame_count"]
        if tier == "standard":
            bounds = [bisect_left(kept, index) for index in range(old_fc)] + [count]
        elif old_durs and uniform_ms is None and tier == "uhd" and count != old_fc:
            bounds = [0]
            uhd_target_ms = 1000 / UHD_PROFILES[pet_id]["fps"]
            for duration in old_durs:
                d_int = int(duration)
                k = max(2, round(d_int / uhd_target_ms)) if d_int >= 32 else 1
                bounds.append(bounds[-1] + k)
        elif old_samples and count != old_fc:
            bounds = _frame_boundaries(old_fc, count, [min(s, n_raw - 1) for s in old_samples], plan["positions"])
        else:
            bounds = _frame_boundaries(old_fc, count)
        plan["boundaries"] = bounds
        _rescale_events(plan, None, "", bounds)
        if tier == "uhd" and not has_pose_fit and plan["frame_ms"] in (16, 17):
            plan["frame_durations"] = _sixty_fps_durations(count)
            plan["frame_ms"] = None
    return plans


def _build_master_frame_pool(
    tier_plans: dict[str, dict[str, Any]],
) -> tuple[list[float], dict[str, list[int]]]:
    """Build ONE deduplicated frame pool per action so HD & Standard reuse UHD matted frames with zero redundant GPU work."""
    positions = sorted({position for plan in tier_plans.values() for position in plan["positions"]})
    indices = {position: index for index, position in enumerate(positions)}
    return positions, {
        tier: [indices[position] for position in plan["positions"]]
        for tier, plan in tier_plans.items()
    }


def _load_gimm_vfi(gimm_root: Path):
    import tempfile
    gimm_root = gimm_root.resolve()
    if os.name == "nt" and not os.environ.get("CUDA_PATH"):
        try:
            import nvidia.cuda_runtime as _crt
            _rt_dir = Path(_crt.__path__[0])
            if _rt_dir.is_dir():
                os.environ["CUDA_PATH"] = str(_rt_dir)
            _bins = []
            for _pkg in ("cuda_runtime", "cuda_nvrtc"):
                _b = _rt_dir.parent / _pkg / "bin"
                if _b.is_dir():
                    _bins.append(str(_b))
            if _bins:
                os.environ["PATH"] = ";".join(_bins + [os.environ.get("PATH", "")])
        except Exception:
            pass
    import cupy
    import torch

    _patch_gimm_vfi(gimm_root)
    cupy.cuda.compile_with_cache = lambda code, *a, **kw: cupy.RawModule(code=code)

    prev_cwd = os.getcwd()
    os.chdir(gimm_root)
    try:
        if str(gimm_root / "src") not in sys.path:
            sys.path.insert(0, str(gimm_root / "src"))
        from models import create_model
        from utils.setup import single_setup
        from utils.utils import InputPadder

        args = SimpleNamespace(
            model_config="configs/gimmvfi/gimmvfi_r_arb.yaml",
            load_path="pretrained_ckpt/gimmvfi_r_arb_lpips.pt",
            result_path=str(Path(tempfile.gettempdir()) / "gimm_vfi_work"),
            postfix="",
            eval=True,
            seed=0,
        )
        cfg = single_setup(args, [])
        model, _ = create_model(cfg.arch)
        ckpt = torch.load(args.load_path, map_location="cpu", weights_only=False)
        model.load_state_dict(ckpt["state_dict"], strict=True)
        model = model.cuda().eval()
    finally:
        os.chdir(prev_cwd)
    return model, InputPadder


def _run_phase1_vfi(
    pet_id: str,
    base_spec: PetSpec,
    raw_spec_data: dict[str, Any],
    tiers: list[str],
    work_dir: Path,
    gimm_root: Path,
    *,
    max_height: int,
    vfi_ds: float,
    sr_dirs: dict[str, Path] | None = None,
    sr_min_height: int = 0,
    birefnet_batch: int = 0,
    cleanup_intermediates: bool = False,
) -> dict[str, dict[str, Any]]:
    import torch

    plan_file = work_dir / "action_plans.json"
    vfi_root = work_dir / "vfi_rgb"
    vfi_root.mkdir(parents=True, exist_ok=True)
    sr_dirs = sr_dirs or {}

    direct_actions = [act for act in base_spec.actions if act.video is not None]
    saved_plans = _read_cache_record(plan_file)
    action_plans = {act.name: saved_plans[act.name] for act in direct_actions if act.name in saved_plans}

    effect = raw_spec_data.get("form_transition_effect") or {}
    swap_action = effect.get("action")
    visited: set[str] = set()
    while swap_action and swap_action not in visited:
        visited.add(swap_action)
        cfg = raw_spec_data["actions"][swap_action]
        source = cfg.get("mirror_of") or cfg.get("copy_from")
        if not source:
            break
        swap_action = source

    vfi_model = None
    InputPadder = None
    io_pool = ThreadPoolExecutor(max_workers=6)
    t_phase = time.time()

    try:
        for idx, act in enumerate(direct_actions, start=1):
            act_dir = vfi_root / act.name
            done_marker = act_dir / "_done.json"
            eff_max_h = _effective_action_max_height(act, raw_spec_data, pet_id, tiers, max_height)
            used_sr = act.name in sr_dirs
            source_key = _phase1_source_key(act, raw_spec_data, pet_id, tiers, eff_max_h, vfi_ds, sr_min_height)
            plan = _matching_action_plan(action_plans, act.name, source_key, tiers)
            if plan is not None:
                matte_dir = work_dir / "matted" / act.name
                if (_cached_vfi_frames(act_dir, plan) or (
                        (matte_dir / "_done.json").is_file() and _cached_matted_frames(
                            matte_dir, plan, _phase2_fingerprint(base_spec, birefnet_batch, plan=plan, action=act)
                        ))):
                    if used_sr and cleanup_intermediates:
                        shutil.rmtree(sr_dirs[act.name], ignore_errors=True)
                    print(f"[Phase1 VFI {idx:02d}/{len(direct_actions)}] {act.name}: CACHED ({plan['pool_count']} frames)", flush=True)
                    continue

            t0 = time.time()
            raw_dir: Path | None = None
            if used_sr:
                raw_paths = sorted(sr_dirs[act.name].glob("raw_*.png"))
                if not raw_paths:
                    raise RuntimeError(f"SR directory has 0 frames for {act.name}: {sr_dirs[act.name]}")
            else:
                raw_dir = work_dir / "_tmp_raw" / act.name
                if raw_dir.exists():
                    shutil.rmtree(raw_dir)
                raw_paths = _extract_raw_24fps(
                    act.video,
                    raw_dir,
                    trim_start_sec=act.trim_start_sec,
                    trim_end_sec=act.trim_end_sec,
                    max_height=eff_max_h,
                )
            n_raw = len(raw_paths)
            act_dict = raw_spec_data["actions"][act.name]
            tier_plans = _plan_action_tiers(
                pet_id, act_dict, n_raw, tiers,
                swap_frame=effect.get("swap_frame") if swap_action == act.name else None,
            )
            master_pos, tier_indices = _build_master_frame_pool(tier_plans)

            act_dir.mkdir(parents=True, exist_ok=True)
            done_marker.unlink(missing_ok=True)

            # Group needed frames by raw pair (i, i+1) so each pair runs GIMM-VFI ONCE
            pair_jobs: dict[int, list[tuple[int, float]]] = {}
            direct_copies: list[tuple[int, int]] = []
            for out_idx, pos in enumerate(master_pos):
                lo = int(math.floor(pos))
                lo = max(0, min(lo, n_raw - 1))
                frac = pos - lo
                if frac < 0.025 or lo >= n_raw - 1:
                    direct_copies.append((out_idx, lo))
                elif frac > 0.975:
                    direct_copies.append((out_idx, min(lo + 1, n_raw - 1)))
                else:
                    pair_jobs.setdefault(lo, []).append((out_idx, float(frac)))

            futures: list[Future] = []

            def _copy_raw(src: Path, dst: Path) -> None:
                shutil.copyfile(src, dst)

            def _save_bgr(bgr: np.ndarray, dst: Path) -> None:
                if not cv2.imwrite(str(dst), bgr, [cv2.IMWRITE_PNG_COMPRESSION, 1]):
                    raise OSError(f"Could not save interpolated frame {dst}")

            for out_idx, raw_idx in direct_copies:
                futures.append(io_pool.submit(_copy_raw, raw_paths[raw_idx], act_dir / f"f_{out_idx:04d}.png"))

            interp_count = sum(len(v) for v in pair_jobs.values())
            if interp_count > 0:
                if vfi_model is None:
                    print("[Phase1 VFI] Loading GIMM-VFI-R-P on CUDA...", flush=True)
                    vfi_model, InputPadder = _load_gimm_vfi(gimm_root)

                prev_raw_idx = -1
                prev_rgb_t = None
                for lo_idx in sorted(pair_jobs):
                    jobs = pair_jobs[lo_idx]
                    if prev_raw_idx == lo_idx and prev_rgb_t is not None:
                        t0_img = prev_rgb_t
                    else:
                        bgr0 = cv2.imread(str(raw_paths[lo_idx]), cv2.IMREAD_COLOR)
                        rgb0 = cv2.cvtColor(bgr0, cv2.COLOR_BGR2RGB)
                        t0_img = torch.from_numpy(rgb0).permute(2, 0, 1).float().unsqueeze(0).div_(255.0).cuda()

                    bgr1 = cv2.imread(str(raw_paths[lo_idx + 1]), cv2.IMREAD_COLOR)
                    rgb1 = cv2.cvtColor(bgr1, cv2.COLOR_BGR2RGB)
                    t1_img = torch.from_numpy(rgb1).permute(2, 0, 1).float().unsqueeze(0).div_(255.0).cuda()
                    prev_raw_idx = lo_idx + 1
                    prev_rgb_t = t1_img

                    padder = InputPadder(t0_img.shape, 32)
                    p0, p1 = padder.pad(t0_img, t1_img)
                    xs = torch.cat((p0.unsqueeze(2), p1.unsqueeze(2)), dim=2)
                    t_vals = [t for _, t in jobs]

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
                        out = vfi_model(xs, ci, t=ts, ds_factor=vfi_ds)
                        preds = [padder.unpad(im) for im in out["imgt_pred"]]

                    for (out_idx, _), pred in zip(jobs, preds):
                        rgb_u8 = (
                            pred[0]
                            .clamp(0.0, 1.0)
                            .mul(255.0)
                            .round()
                            .byte()
                            .permute(1, 2, 0)
                            .cpu()
                            .numpy()
                        )
                        bgr_u8 = cv2.cvtColor(rgb_u8, cv2.COLOR_RGB2BGR)
                        futures.append(io_pool.submit(_save_bgr, bgr_u8, act_dir / f"f_{out_idx:04d}.png"))

                    del xs, p0, p1, out, preds

            for fut in futures:
                fut.result()

            if raw_dir is not None:
                shutil.rmtree(raw_dir, ignore_errors=True)
            action_plans[act.name] = {
                "source_key": source_key,
                "positions": master_pos,
                "raw_count": n_raw,
                "pool_count": len(master_pos),
                "interp_count": interp_count,
                "tiers": {
                    t: {
                        "frame_count": tp["frame_count"],
                        "frame_ms": tp["frame_ms"],
                        "frame_durations": tp["frame_durations"],
                        "travel_start_frame": tp["travel_start_frame"],
                        "travel_end_frame": tp["travel_end_frame"],
                        "pool_indices": tier_indices[t],
                        "boundaries": tp["boundaries"],
                    }
                    for t, tp in tier_plans.items()
                },
            }
            plan_file.write_text(json.dumps(action_plans, indent=2), encoding="utf-8")
            done_marker.write_text(
                json.dumps({"fingerprint": _fingerprint(action_plans[act.name])}), encoding="utf-8"
            )
            if used_sr and cleanup_intermediates:
                shutil.rmtree(sr_dirs[act.name], ignore_errors=True)
            dt = time.time() - t0
            elapsed = time.time() - t_phase
            eta = (elapsed / idx) * (len(direct_actions) - idx)
            print(
                f"[Phase1 VFI {idx:02d}/{len(direct_actions)}] {act.name:20s}: "
                f"raw={n_raw:3d} -> pool={len(master_pos):3d} (vfi={interp_count:3d}) "
                f"in {dt:5.1f}s | elapsed={elapsed/60:.1f}m ETA={eta/60:.1f}m",
                flush=True,
            )
    finally:
        io_pool.shutdown(wait=True)
        if vfi_model is not None:
            del vfi_model
        gc.collect()
        torch.cuda.empty_cache()

    print(f"[Phase1 VFI] COMPLETE in {(time.time() - t_phase)/60:.1f} min!", flush=True)
    return action_plans


def _run_phase2_birefnet(
    base_spec: PetSpec,
    action_plans: dict[str, dict[str, Any]],
    work_dir: Path,
    *,
    birefnet_batch: int = 0,
    cleanup_intermediates: bool = False,
) -> tuple[dict[str, list[Path]], Path | None]:
    import torch
    from transformers import AutoModelForImageSegmentation

    vfi_root = work_dir / "vfi_rgb"
    matte_root = work_dir / "matted"
    matte_root.mkdir(parents=True, exist_ok=True)

    direct_actions = [act for act in base_spec.actions if act.video is not None]
    mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
    std = np.array([0.229, 0.224, 0.225], dtype=np.float32)

    requested_batch = birefnet_batch
    if birefnet_batch <= 0:
        vram_gb = torch.cuda.get_device_properties(0).total_memory / 1e9 if torch.cuda.is_available() else 0.0
        birefnet_batch = 4 if vram_gb >= 32.0 else 1

    bm = None

    def _ensure_birefnet():
        nonlocal bm
        if bm is None:
            print(f"[Phase2 BiRefNet] Loading ZhengPeng7/BiRefNet_HR-matting FP16 on CUDA (batch={birefnet_batch})...", flush=True)
            bm = (
                AutoModelForImageSegmentation.from_pretrained(
                    "ZhengPeng7/BiRefNet_HR-matting", trust_remote_code=True
                )
                .to("cuda", dtype=torch.float16)
                .eval()
            )
        return bm

    def _predict_alpha_batch_u8(rgb_pils: list[Image.Image]) -> list[np.ndarray]:
        nonlocal birefnet_batch
        model = _ensure_birefnet()
        if not rgb_pils:
            return []
        orig_sizes = [im.size for im in rgb_pils]
        th, tw = _target_birefnet_size(*orig_sizes[0])
        tensors = []
        for im in rgb_pils:
            resized = im.resize((tw, th), Image.Resampling.BILINEAR)
            arr = (np.asarray(resized, dtype=np.float32) / 255.0 - mean) / std
            tensors.append(torch.from_numpy(arr).permute(2, 0, 1))
        inp = torch.stack(tensors, dim=0).to("cuda", dtype=torch.float16)
        try:
            with torch.inference_mode():
                alphas = model(inp)[-1].sigmoid()[:, 0].float().cpu().numpy()
        except torch.cuda.OutOfMemoryError:
            del inp
            torch.cuda.empty_cache()
            if len(rgb_pils) == 1:
                raise
            print(f"[Phase2 BiRefNet] OOM at batch={len(rgb_pils)}, falling back to batch=1", flush=True)
            birefnet_batch = 1
            return [_predict_alpha_batch_u8([im])[0] for im in rgb_pils]
        del inp
        return [
            np.clip(cv2.resize(alpha, orig_size, interpolation=cv2.INTER_LINEAR) * 255.0, 0.0, 255.0).astype(np.uint8)
            for alpha, orig_size in zip(alphas, orig_sizes)
        ]

    def _predict_alpha_u8(rgb_pil: Image.Image) -> np.ndarray:
        return _predict_alpha_batch_u8([rgb_pil])[0]

    matted_by_action: dict[str, list[Path]] = {}
    cpu_pool = ThreadPoolExecutor(max_workers=8)
    t_phase = time.time()
    total_frames = sum(action_plans[a.name]["pool_count"] for a in direct_actions)
    done_frames = 0

    try:
        # Matte canonical reference image first if configured
        ref_matte_path: Path | None = None
        if base_spec.reference_image and base_spec.reference_image.is_file():
            ref_matte_path = matte_root / "_canonical_master.png"
            ref_marker = matte_root / "_canonical_done.json"
            reference_key = _phase2_fingerprint(base_spec, requested_batch, reference=base_spec.reference_image)
            if not ref_matte_path.is_file() or _read_cache_record(ref_marker).get("fingerprint") != reference_key:
                ref_marker.unlink(missing_ok=True)
                with Image.open(base_spec.reference_image) as ref_im:
                    ref_rgb = ref_im.convert("RGB")
                ref_alpha = _predict_alpha_u8(ref_rgb)
                ref_rgba = compose_birefnet_matte(
                    ref_rgb, ref_alpha, corner_zero_px=base_spec.matting.corner_zero_px
                )
                ref_rgba.save(ref_matte_path, compress_level=1)
                ref_marker.write_text(json.dumps({"fingerprint": reference_key}), encoding="utf-8")
                print(f"[Phase2 BiRefNet] Matted canonical master -> {ref_matte_path.name}", flush=True)

        for idx, act in enumerate(direct_actions, start=1):
            plan = action_plans[act.name]
            n_frames = plan["pool_count"]
            act_vfi_dir = vfi_root / act.name
            act_matte_dir = matte_root / act.name
            done_marker = act_matte_dir / "_done.json"
            out_paths = [act_matte_dir / f"m_{i:04d}.png" for i in range(n_frames)]

            fingerprint = _phase2_fingerprint(base_spec, requested_batch, plan=plan, action=act)
            cached = _cached_matted_frames(act_matte_dir, plan, fingerprint)
            if cached is not None:
                matted_by_action[act.name] = cached
                if cleanup_intermediates and act_vfi_dir.exists():
                    shutil.rmtree(act_vfi_dir, ignore_errors=True)
                done_frames += n_frames
                print(f"[Phase2 BiRefNet {idx:02d}/{len(direct_actions)}] {act.name}: CACHED ({n_frames} frames)", flush=True)
                continue

            t0 = time.time()
            act_matte_dir.mkdir(parents=True, exist_ok=True)
            done_marker.unlink(missing_ok=True)

            # Remap glow_only_regions to master pool frame count if present
            remapped_glow: dict[int, tuple[tuple[float, float, float, float], ...]] = {}
            if act.glow_only_regions:
                # Map each authored interval onto the union of exact tier samples.
                raw_map = {}
                for tp in plan["tiers"].values():
                    for key, boxes in act.glow_only_regions.items():
                        start, end = tp["boundaries"][int(key):int(key) + 2]
                        for pool_index in tp["pool_indices"][start:end]:
                            raw_map[pool_index] = boxes
                remapped_glow = {int(k): tuple(tuple(float(v) for v in b) for b in boxes) for k, boxes in raw_map.items()}

            if act.overlay_alpha_mode == "additive_black":
                for i in range(n_frames):
                    with Image.open(act_vfi_dir / f"f_{i:04d}.png") as im:
                        extract_additive_black(im).save(out_paths[i], compress_level=1)
            else:
                futures: list[Future] = []
                rescue_fx = bool(act.rescue_optical_fx or act.rescue_detached_fx)
                corner_zero = base_spec.matting.corner_zero_px
                rec_trails = bool(act.recover_luminous_trails)

                def _post_and_save(
                    frame_idx: int,
                    rgb_img: Image.Image,
                    alpha_u8: np.ndarray,
                    dst_path: Path,
                    frame_regions: tuple[tuple[float, float, float, float], ...],
                ) -> None:
                    bg_rgb = sample_corner_bg(np.asarray(rgb_img))
                    matted = compose_birefnet_matte(
                        rgb_img,
                        alpha_u8,
                        bg_rgb=bg_rgb,
                        rescue_optical_fx=rescue_fx,
                        corner_zero_px=corner_zero,
                    )
                    if rec_trails or frame_regions:
                        matted = recover_luminous_trails_from_plate(
                            rgb_img,
                            matted,
                            corner_zero_px=corner_zero,
                            glow_only_regions=frame_regions,
                        )
                    matted.save(dst_path, compress_level=1)

                i = 0
                while i < n_frames:
                    bs = max(1, birefnet_batch)
                    batch_indices = list(range(i, min(n_frames, i + bs)))
                    batch_imgs: list[Image.Image] = []
                    for bi in batch_indices:
                        with Image.open(act_vfi_dir / f"f_{bi:04d}.png") as im:
                            batch_imgs.append(im.convert("RGB"))
                    # Split if sizes differ within batch
                    if len({im.size for im in batch_imgs}) == 1:
                        batch_alphas = _predict_alpha_batch_u8(batch_imgs)
                    else:
                        batch_alphas = [_predict_alpha_u8(im) for im in batch_imgs]
                    for bi, rgb_img, alpha_u8 in zip(batch_indices, batch_imgs, batch_alphas):
                        f_reg = remapped_glow.get(bi, ())
                        futures.append(cpu_pool.submit(_post_and_save, bi, rgb_img, alpha_u8, out_paths[bi], f_reg))
                        while len(futures) >= 16:
                            futures.pop(0).result()
                    i += len(batch_indices)

                for fut in futures:
                    fut.result()

                if act.glow_subject_mask is not None:
                    raw_imgs = []
                    for i in range(n_frames):
                        with Image.open(act_vfi_dir / f"f_{i:04d}.png") as image:
                            raw_imgs.append(image.convert("RGB"))
                    effect_only = {k for k, regs in remapped_glow.items() if (0.0, 0.0, 1.0, 1.0) in regs}
                    recovered_paths = recover_exterior_light_cached(
                        raw_imgs,
                        out_paths,
                        act.glow_subject_mask,
                        cache_dir=work_dir / "optical_cache",
                        corner_zero_px=corner_zero,
                        effect_only_frames=effect_only,
                        force=False,
                    )
                    for src_p, dst_p in zip(recovered_paths, out_paths):
                        if src_p != dst_p:
                            shutil.copy2(src_p, dst_p)
                    del raw_imgs

            done_marker.write_text(json.dumps({"fingerprint": fingerprint}), encoding="utf-8")
            if cleanup_intermediates and act_vfi_dir.exists():
                shutil.rmtree(act_vfi_dir, ignore_errors=True)
            matted_by_action[act.name] = out_paths
            done_frames += n_frames
            dt = time.time() - t0
            elapsed = time.time() - t_phase
            fps_rate = done_frames / max(elapsed, 1e-3)
            eta = (total_frames - done_frames) / max(fps_rate, 1e-3)
            print(
                f"[Phase2 BiRefNet {idx:02d}/{len(direct_actions)}] {act.name:20s}: "
                f"{n_frames:3d}f in {dt:5.1f}s ({n_frames/max(dt,0.1):.2f} f/s) "
                f"| total {done_frames}/{total_frames} | elapsed={elapsed/60:.1f}m ETA={eta/60:.1f}m",
                flush=True,
            )
    finally:
        cpu_pool.shutdown(wait=True)
        if bm is not None:
            del bm
        gc.collect()
        torch.cuda.empty_cache()

    print(f"[Phase2 BiRefNet] COMPLETE in {(time.time() - t_phase)/60:.1f} min!", flush=True)
    return matted_by_action, ref_matte_path


def _load_pack_only_cache(
    pet_id: str,
    base_spec: PetSpec,
    raw_spec_data: dict[str, Any],
    tiers: list[str],
    work_dir: Path,
    *,
    max_height: int,
    sr_min_height: int,
    vfi_ds: float,
    birefnet_batch: int,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[Path]], Path | None]:
    recover = "rerun with --gpu-only and the same spec, tiers, and processing options"
    plan_file = work_dir / "action_plans.json"
    plans = _read_cache_record(plan_file)
    if not plans:
        raise RuntimeError(f"--pack-only requires a valid {plan_file}; {recover}")

    matte_root = work_dir / "matted"
    verified_plans: dict[str, dict[str, Any]] = {}
    matted: dict[str, list[Path]] = {}
    for act in base_spec.actions:
        if act.video is None:
            continue
        try:
            height = _effective_action_max_height(act, raw_spec_data, pet_id, tiers, max_height)
            key = _phase1_source_key(act, raw_spec_data, pet_id, tiers, height, vfi_ds, sr_min_height)
            plan = _matching_action_plan(plans, act.name, key, tiers)
            if plan is None:
                raise RuntimeError(f"--pack-only has a missing or stale action plan for {act.name}; {recover}")
            fingerprint = _phase2_fingerprint(base_spec, birefnet_batch, plan=plan, action=act)
        except OSError as exc:
            raise RuntimeError(f"--pack-only could not verify source inputs for {act.name}: {exc}; {recover}") from exc
        cached = _cached_matted_frames(matte_root / act.name, plan, fingerprint)
        if cached is None:
            raise RuntimeError(f"--pack-only has missing or stale matted frames for {act.name}; {recover}")
        verified_plans[act.name] = plan
        matted[act.name] = cached

    ref_matte_path = None
    if base_spec.reference_image and base_spec.reference_image.is_file():
        ref_matte_path = matte_root / "_canonical_master.png"
        key = _phase2_fingerprint(base_spec, birefnet_batch, reference=base_spec.reference_image)
        marker = _read_cache_record(matte_root / "_canonical_done.json")
        if not ref_matte_path.is_file() or marker.get("fingerprint") != key:
            raise RuntimeError(f"--pack-only has a missing or stale canonical matte; {recover}")
    return verified_plans, matted, ref_matte_path


def _matte_images_stream(
    paths: list[Path],
    fx_edge_feather: tuple[float, float] | None = None,
    end_pose_fit: EndPoseFit | None = None,
    start_pose_fit: EndPoseFit | None = None,
):
    def _load_one(index: int, path: Path) -> Image.Image:
        with Image.open(path) as frame:
            matte = frame.convert("RGBA")
        if fx_edge_feather is not None:
            matte = feather_effect_edges(matte, fx_edge_feather)
        if start_pose_fit is not None:
            reverse_index = start_pose_fit.start_frame + start_pose_fit.settle_frame - index
            matte = fit_end_pose(matte, reverse_index, start_pose_fit)
        if end_pose_fit is not None:
            matte = fit_end_pose(matte, index, end_pose_fit)
        return matte

    if len(paths) < 8:
        for index, path in enumerate(paths):
            yield _load_one(index, path)
        return

    workers = min(8, max(2, os.cpu_count() or 4))
    prefetch = workers * 2
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending: list[Future] = []
        for index, path in enumerate(paths):
            pending.append(pool.submit(_load_one, index, path))
            if len(pending) >= prefetch:
                yield pending.pop(0).result()
        for fut in pending:
            yield fut.result()


def _build_tier_spec(
    pet_id: str,
    tier: str,
    base_spec_path: Path,
    raw_spec_data: dict[str, Any],
    action_plans: dict[str, dict[str, Any]],
    out_dir: Path | str,
    *,
    tier_yaml: Path | None = None,
) -> PetSpec:
    data = copy.deepcopy(raw_spec_data)
    data["output_dir"] = str(out_dir)

    base_ratio = float(data.get("atlas", {}).get("pixel_ratio", 1.0) or 1.0)
    prof = TIER_PROFILES[tier][pet_id]
    ratio = float(prof["pixel_ratio"])
    rel_scale = ratio / base_ratio
    atlas = data.setdefault("atlas", {})
    for key in ("cell_width", "cell_height", "columns_per_row", "max_rows_per_atlas", "webp_quality"):
        atlas[key] = int(prof[key])
    atlas["webp_lossless"] = False
    atlas["pixel_ratio"] = ratio
    atlas["row_strips"] = bool(prof["row_strips"])
    atlas["highres_preview_size"] = [atlas["cell_width"], atlas["cell_height"]]

    if rel_scale != 1.0 or tier != "standard":
        align = data.setdefault("align", {})
        for key in ("top_margin_px", "bottom_margin_px", "side_margin_px"):
            if key in align:
                align[key] = max(2, round(int(align[key]) * rel_scale))

        qa = data.setdefault("qa", {})
        qa_mult = rel_scale if base_ratio > 1.0 else rel_scale * 1.25
        for key in ("max_footline_drift_px", "max_anchor_x_drift_px"):
            if key in qa:
                qa[key] = round(float(qa[key]) * qa_mult, 2)

    actions = data.get("actions", {})
    if rel_scale != 1.0:
        for act in actions.values():
            if not isinstance(act, dict):
                continue
            if act.get("cell_size"):
                w_raw, h_raw = act["cell_size"]
                act["cell_size"] = [round(int(w_raw) * rel_scale), round(int(h_raw) * rel_scale)]
            if act.get("anchor_bottom_pad_px"):
                act["anchor_bottom_pad_px"] = round(int(act["anchor_bottom_pad_px"]) * rel_scale)
    upgraded: dict[str, dict[str, Any]] = {}
    for name, act in actions.items():
        if not isinstance(act, dict) or name not in action_plans:
            continue
        t_plan = action_plans[name]["tiers"][tier]
        new_fc = int(t_plan["frame_count"])
        act["frame_count"] = new_fc
        act.pop("sample_frames", None)
        if t_plan["frame_durations"] is not None:
            act["frame_durations"] = list(t_plan["frame_durations"])
            act.pop("frame_ms", None)
        elif t_plan["frame_ms"] is not None:
            act["frame_ms"] = int(t_plan["frame_ms"])
            act.pop("frame_durations", None)
        _rescale_events(act, data.get("form_transition_effect"), name, t_plan["boundaries"])
        upgraded[name] = t_plan

    for name, act in actions.items():
        if not isinstance(act, dict):
            continue
        src = act.get("mirror_of") or act.get("copy_from")
        if src and src in upgraded:
            tp = upgraded[src]
            act["frame_count"] = int(tp["frame_count"])
            if tp["frame_durations"] is not None:
                act["frame_durations"] = list(tp["frame_durations"])
                act.pop("frame_ms", None)
            elif tp["frame_ms"] is not None:
                act["frame_ms"] = int(tp["frame_ms"])
                act.pop("frame_durations", None)
            _rescale_events(act, data.get("form_transition_effect"), name, tp["boundaries"])
            upgraded[name] = tp

    tier_yaml = tier_yaml or base_spec_path.parent / f"_colab_{pet_id}_{tier}.yaml"
    tier_yaml.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return load_spec(tier_yaml)


def _render_dual_backdrop_qa(
    pet_id: str,
    tier: str,
    aligned: dict[str, AlignedAction],
    qa_out_dir: Path,
) -> None:
    """Render compact dual-backdrop (#FFFFFF white & #11151F dark) overview + 60fps consecutive-frame zoom strip."""
    qa_out_dir.mkdir(parents=True, exist_ok=True)
    # Pick representative midpoint frames of all unique direct actions
    items = [(name, aa) for name, aa in aligned.items() if aa.frames]
    thumb_w, thumb_h = 220, 284
    cols = 8
    rows = math.ceil(len(items) / cols)
    pad = 6
    banner_h = 36
    sw = cols * (thumb_w + pad) + pad
    sh = banner_h + rows * (thumb_h + pad) + pad

    for bg_name, bg_rgb in (("white", (255, 255, 255)), ("dark", (17, 21, 31))):
        canvas = Image.new("RGB", (sw, sh), bg_rgb)
        draw = ImageDraw.Draw(canvas)
        draw.rectangle([0, 0, sw, banner_h], fill=(20, 24, 34))
        draw.text((12, 10), f"{pet_id} [{tier.upper()}] dual-backdrop QA ({bg_name}) - {len(items)} actions", fill=(245, 248, 252))
        for i, (name, aa) in enumerate(items):
            r, c = divmod(i, cols)
            x = pad + c * (thumb_w + pad)
            y = banner_h + pad + r * (thumb_h + pad)
            raw_mid = aa.frames[len(aa.frames) // 2]
            scale_t = min(thumb_w / raw_mid.width, (thumb_h - 18) / raw_mid.height)
            tw_i = max(1, round(raw_mid.width * scale_t))
            th_i = max(1, round(raw_mid.height * scale_t))
            mid_f = raw_mid.resize((tw_i, th_i), Image.Resampling.LANCZOS)
            ox = x + (thumb_w - tw_i) // 2
            oy = y + 18 + ((thumb_h - 18) - th_i) // 2
            canvas.paste(mid_f, (ox, oy), mid_f)
            draw.rectangle([x, y, x + thumb_w, y + 18], fill=(15, 18, 24))
            draw.text((x + 4, y + 3), f"{name[:20]} ({len(aa.frames)}f)", fill=(255, 255, 255))
        canvas.save(qa_out_dir / f"{pet_id}_{tier}_{bg_name}.png", compress_level=3)

    # For UHD 60fps, render a 1:1 6-consecutive-frame VFI strip from up to 3 hero actions
    if tier == "uhd":
        hero_candidates = [
            k for k in (
                "reincarnationLight", "ringInferno", "moonVeilSeal", "moveRight", "burstRight",
                "blowTea", "pipaCast", "lotusDance", "idle",
            )
            if k in aligned and len(aligned[k].frames) >= 12
        ][:3]
        if hero_candidates:
            cw, ch = aligned[hero_candidates[0]].frames[0].size
            scale = min(1.0, 360 / cw)
            tw, th = round(cw * scale), round(ch * scale)
            n_seq = 6
            zw = n_seq * (tw + 4) + 4
            zh = len(hero_candidates) * (th + 24) + 32
            for bg_name, bg_rgb in (("dark", (17, 21, 31)), ("white", (255, 255, 255))):
                zcanvas = Image.new("RGB", (zw, zh), bg_rgb)
                zdraw = ImageDraw.Draw(zcanvas)
                zdraw.rectangle([0, 0, zw, 28], fill=(20, 24, 34))
                zdraw.text((10, 7), f"{pet_id} UHD 60FPS consecutive VFI frames ({bg_name})", fill=(245, 248, 252))
                for r_idx, hname in enumerate(hero_candidates):
                    aa = aligned[hname]
                    start = len(aa.frames) // 2 - 2
                    y0 = 32 + r_idx * (th + 24)
                    zdraw.rectangle([0, y0, zw, y0 + 20], fill=(32, 38, 50))
                    zdraw.text((8, y0 + 3), f"{hname} frames {start}..{start+n_seq-1} / {len(aa.frames)}", fill=(255, 255, 255))
                    for k in range(n_seq):
                        raw_f = aa.frames[start + k]
                        sc = min(tw / raw_f.width, th / raw_f.height)
                        fw, fh = max(1, round(raw_f.width * sc)), max(1, round(raw_f.height * sc))
                        fr = raw_f.resize((fw, fh), Image.Resampling.LANCZOS)
                        x0 = 4 + k * (tw + 4) + (tw - fw) // 2
                        zcanvas.paste(fr, (x0, y0 + 22 + (th - fh) // 2), fr)
                zcanvas.save(qa_out_dir / f"{pet_id}_uhd60_vfi_strip_{bg_name}.png", compress_level=3)

        # Also save a 1:1 native-pixel upper-body detail sheet (for 300% zoom sharpness inspection)
        items_keys = [name for name, _ in items]
        step_d = max(1, len(items_keys) // 6)
        detail_names = items_keys[::step_d][:6]
        if detail_names:
            crop_w, crop_h = 560, 560
            cols_d = min(3, len(detail_names))
            rows_d = math.ceil(len(detail_names) / cols_d)
            dw = cols_d * (crop_w + 8) + 8
            dh = 34 + rows_d * (crop_h + 26) + 8
            dcanvas = Image.new("RGB", (dw, dh), (20, 24, 34))
            ddraw = ImageDraw.Draw(dcanvas)
            ddraw.text((10, 9), f"{pet_id} UHD 1:1 NATIVE PIXEL FACE/UPPER-BODY SHARPNESS QA", fill=(245, 248, 252))
            for di, dname in enumerate(detail_names):
                rr, cc = divmod(di, cols_d)
                fr = aligned[dname].frames[len(aligned[dname].frames) // 2]
                bbox = fr.getchannel("A").getbbox()
                if bbox:
                    cx = (bbox[0] + bbox[2]) // 2
                    cy = bbox[1] + min(crop_h // 2 - 20, max(0, (bbox[3] - bbox[1]) // 4))
                else:
                    cx, cy = fr.width // 2, fr.height // 3
                x0 = max(0, min(fr.width - crop_w, cx - crop_w // 2))
                y0 = max(0, min(fr.height - crop_h, cy - crop_h // 2))
                patch = fr.crop((x0, y0, min(fr.width, x0 + crop_w), min(fr.height, y0 + crop_h)))
                px = 8 + cc * (crop_w + 8)
                py = 34 + rr * (crop_h + 26)
                ddraw.rectangle([px, py, px + crop_w, py + 22], fill=(32, 38, 50))
                ddraw.text((px + 6, py + 4), f"{dname} ({fr.width}x{fr.height} native 1:1)", fill=(255, 255, 255))
                bg_tile = Image.new("RGB", (crop_w, crop_h), (24, 28, 38))
                bg_tile.paste(patch, (0, 0), patch)
                dcanvas.paste(bg_tile, (px, py + 22))
            dcanvas.save(qa_out_dir / f"{pet_id}_uhd60_1to1_detail_qa.png", compress_level=3)


def _zip_directory(src_dir: Path, zip_path: Path, arc_prefix: str) -> None:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w") as zf:
        for f in sorted(src_dir.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(src_dir).as_posix()
            comp = zipfile.ZIP_STORED if f.suffix.lower() == ".webp" else zipfile.ZIP_DEFLATED
            zf.write(f, f"{arc_prefix}/{rel}", compress_type=comp)
    size_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"[ZIP] {zip_path.name}: {size_mb:.2f} MiB", flush=True)


def _copy_voice_assets(pet_id: str, pack_dir: Path, voice_dir: Path | None) -> None:
    source = voice_dir or REPO_ROOT / "src/shiyi_desktop_pet/resources/pets" / pet_id
    definition = PetRegistry._load_definition(pack_dir, is_bundled=False)
    if voice_dir is not None and not (source / "voice.json").is_file():
        raise ValueError(f"explicit voice directory has no voice.json: {source}")
    if voice := load_voice_pack(source, definition):
        for file in voice.files:
            shutil.copy2(file, pack_dir / file.name)
    if music := load_music_pack(source, definition):
        shutil.copy2(music.manifest_path, pack_dir / music.manifest_path.name)
        for file in music.all_files:
            shutil.copy2(file, pack_dir / file.name)


_ALIGN_GC_THRESHOLD_FRAMES = 400


def _spill_aligned_to_disk(
    aa: AlignedAction,
    act_dir: Path,
    io_pool: ThreadPoolExecutor,
) -> AlignedAction:
    """Keep only paths and alignment metadata once the action has been written."""
    act_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    futures: list[Future] = []

    def _save_png(img: Image.Image, dst: Path) -> None:
        img.save(dst, format="PNG", compress_level=1)

    for i, frame in enumerate(aa.frames):
        dst = act_dir / f"a_{i:04d}.png"
        paths.append(dst)
        futures.append(io_pool.submit(_save_png, frame, dst))
    for fut in futures:
        fut.result()
    return AlignedAction(
        frames=DiskFrameSequence(paths),
        highres_frames=(),
        metrics=aa.metrics,
        allow_vertical_motion=aa.allow_vertical_motion,
        stabilize_body_motion=aa.stabilize_body_motion,
    )


def _run_phase3_pack_all(
    pet_id: str,
    base_spec_path: Path,
    raw_spec_data: dict[str, Any],
    tiers: list[str],
    action_plans: dict[str, dict[str, Any]],
    matted_by_action: dict[str, list[Path]],
    ref_matte_path: Path | None,
    work_dir: Path,
    out_zip_dir: Path,
    voice_dir: Path | None = None,
) -> dict[str, Any]:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    qa_dir = work_dir / "qa_bundle" / "-".join(sorted(tiers))
    qa_dir.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {"pet_id": pet_id, "tiers": {}}

    for tier in tiers:
        t0 = time.time()
        tier_out = work_dir / "packs" / tier
        if tier_out.exists():
            shutil.rmtree(tier_out)
        tier_spec = _build_tier_spec(pet_id, tier, base_spec_path, raw_spec_data, action_plans, tier_out)
        print(
            f"\n[Phase3 Pack] === {pet_id} [{tier.upper()}] "
            f"cell={tier_spec.atlas.cell_width}x{tier_spec.atlas.cell_height} "
            f"pr={tier_spec.atlas.pixel_ratio} row_strips={tier_spec.atlas.row_strips} ===",
            flush=True,
        )

        # Build tier-specific matted path slices from the unified matted pool
        tier_matted: dict[str, list[Path]] = {}
        for act in tier_spec.actions:
            if act.name not in matted_by_action:
                continue
            pool_paths = matted_by_action[act.name]
            pool_indices = action_plans[act.name]["tiers"][tier]["pool_indices"]
            tier_matted[act.name] = [pool_paths[i] for i in pool_indices]

        aligned_cache_dir = work_dir / "aligned_cache" / tier
        if aligned_cache_dir.exists():
            shutil.rmtree(aligned_cache_dir, ignore_errors=True)
        aligned_cache_dir.mkdir(parents=True, exist_ok=True)

        aligned: dict[str, AlignedAction] = {}
        body_paths: dict[str, list[Path]] = {}
        direct_total = sum(1 for act in tier_spec.actions if act.name in tier_matted)
        direct_done = 0

        try:
            with ThreadPoolExecutor(max_workers=8) as io_pool:
                def _finalize_direct(act_spec, aa: AlignedAction, t_act: float) -> AlignedAction:
                    nonlocal direct_done
                    if act_spec.warm_rgb_gain is not None:
                        aa = aa.with_warm_rgb_gain(act_spec.warm_rgb_gain, act_spec.warm_rgb_gain_end)
                    n_f = len(aa.frames)
                    spilled = _spill_aligned_to_disk(aa, aligned_cache_dir / act_spec.name, io_pool)
                    direct_done += 1
                    print(
                        f"[Phase3 Align {direct_done:02d}/{direct_total}] {act_spec.name:20s}: "
                        f"{n_f:3d}f aligned+spilled in {time.time() - t_act:4.1f}s",
                        flush=True,
                    )
                    return spilled

                for act in tier_spec.actions:
                    paths = tier_matted.get(act.name)
                    if paths is None:
                        continue
                    if tier_spec.is_overlay_action(act):
                        t_act = time.time()
                        aa = align_overlay_action(
                            _matte_images_stream(paths, act.fx_edge_feather, act.end_pose_fit, act.start_pose_fit),
                            (tier_spec.atlas.cell_width, tier_spec.atlas.cell_height),
                            tier_spec.atlas.highres_preview_size,
                        )
                        aligned[act.name] = _finalize_direct(act, aa, t_act)
                        del aa
                        if len(aligned[act.name].frames) > _ALIGN_GC_THRESHOLD_FRAMES:
                            gc.collect()
                    else:
                        body_paths[act.name] = paths

                if body_paths:
                    t_env = time.time()
                    ref_path = ref_matte_path if (ref_matte_path and ref_matte_path.is_file()) else body_paths.get("idle", next(iter(body_paths.values())))[0]
                    fixed_camera = tier_spec.align.mode == "fixed_camera"
                    envelope_frames = (
                        frame
                        for act in tier_spec.actions
                        if act.cell_size is None and (fixed_camera or not act.allow_vertical_motion)
                        for frame in _matte_images_stream(
                            body_paths.get(act.name, []), act.fx_edge_feather, act.end_pose_fit, act.start_pose_fit
                        )
                    )
                    with Image.open(ref_path) as ref_im:
                        aligner = FrameAligner(
                            ref_im.convert("RGBA"),
                            (tier_spec.atlas.cell_width, tier_spec.atlas.cell_height),
                            tier_spec.atlas.highres_preview_size,
                            tier_spec.align,
                            envelope_frames=envelope_frames,
                        )
                    print(
                        f"[Phase3 Envelope] scanned in {time.time() - t_env:.1f}s "
                        f"(canonical_scale={aligner.canonical_scale:.4f})",
                        flush=True,
                    )
                    for act in tier_spec.actions:
                        if act.name in body_paths:
                            t_act = time.time()
                            stream = _matte_images_stream(
                                body_paths[act.name], act.fx_edge_feather, act.end_pose_fit, act.start_pose_fit
                            )
                            if act.cell_size is not None:
                                aa = aligner.align_wide_action(
                                    stream,
                                    act.cell_size,
                                    allow_vertical_motion=True,
                                    stabilize_body_motion=act.stabilize_body_motion,
                                    moving_body=act.role == "move",
                                    anchor_bottom_pad_px=act.anchor_bottom_pad_px,
                                )
                            else:
                                aa = aligner.align_action(
                                    stream,
                                    allow_vertical_motion=act.allow_vertical_motion,
                                    planted_foot_region=act.planted_foot_region,
                                    stabilize_body_motion=act.stabilize_body_motion,
                                    moving_body=act.role == "move",
                                )
                            aligned[act.name] = _finalize_direct(act, aa, t_act)
                            # Rebinding aa on the next iteration would retain both actions during alignment.
                            del aa
                            if len(aligned[act.name].frames) > _ALIGN_GC_THRESHOLD_FRAMES:
                                gc.collect()

            for act in tier_spec.actions:
                if act.name in aligned:
                    continue
                if act.copy_from:
                    src = aligned[act.copy_from]
                    aligned[act.name] = src.mirrored() if act.flip_horizontal else src
                elif act.mirror_of:
                    aligned[act.name] = aligned[act.mirror_of].mirrored()

            print(f"[Phase3 WebP+QA] Encoding rowStrips & verifying {pet_id} [{tier.upper()}]...", flush=True)
            report = pack_and_verify(tier_spec, aligned, skip_previews=True)
            _require_pack_qa(report)
            _render_dual_backdrop_qa(pet_id, tier, aligned, qa_dir)
        finally:
            del aligned
            gc.collect()
            shutil.rmtree(aligned_cache_dir, ignore_errors=True)

        pack_dir = tier_spec.output_dir / tier_spec.pet_id
        zip_name = f"{pet_id}-{tier}.zip"
        _copy_voice_assets(pet_id, pack_dir, voice_dir)
        if tier in ("hd", "uhd"):
            meta = package_hd_zip(pet_id, pack_dir, tier=tier, out_dir=out_zip_dir)
            zip_name = meta["filename"]
        else:
            definition = PetRegistry._load_definition(pack_dir, is_bundled=False)
            out_zip_dir.mkdir(parents=True, exist_ok=True)
            _write_hd_archive(definition, out_zip_dir / zip_name)
            with (out_zip_dir / zip_name).open("rb") as archive:
                digest = file_digest(archive, "sha256").hexdigest()
            meta = {"pet_id": pet_id, "tier": tier, "version": STANDARD_PROFILES[pet_id]["version"],
                    "filename": zip_name, "sha256": digest,
                    "size_bytes": (out_zip_dir / zip_name).stat().st_size}
            (out_zip_dir / f"{pet_id}-{tier}.meta.json").write_text(json.dumps(meta), encoding="utf-8")

        tier_report_path = qa_dir / f"{pet_id}_{tier}_report.json"
        tier_report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        summary["tiers"][tier] = {
            "schema_ok": report.get("schema_ok"),
            "manifest_ok": report.get("manifest_ok"),
            "pillow_ok": report.get("pillow_ok"),
            "qt_webp_ok": report.get("qt_webp", {}).get("ok"),
            "all_gates_pass": report.get("all_gates_pass"),
            "atlases": len(report.get("atlases", {})),
            "decoded_pixels": report.get("total_decoded_pixels"),
            "atlas_mib": round(report.get("total_atlas_bytes", 0) / (1024 * 1024), 2),
            "zip": zip_name,
            "seconds": round(time.time() - t0, 1),
        }
        print(
            f"[Phase3 Pack] {pet_id} [{tier.upper()}] DONE in {time.time()-t0:.1f}s: "
            f"schema={report.get('schema_ok')} manifest={report.get('manifest_ok')} "
            f"qt={report.get('qt_webp', {}).get('ok')} gates={report.get('all_gates_pass')} "
            f"atlases={len(report.get('atlases', {}))} "
            f"pixels={report.get('total_decoded_pixels', 0):,}",
            flush=True,
        )
        gc.collect()

    (qa_dir / f"{pet_id}_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _zip_directory(qa_dir, out_zip_dir / f"{pet_id}-qa.zip", f"{pet_id}-qa")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Colab 60 FPS AI-SR + GIMM-VFI-R-P + BiRefNet_HR-matting multi-tier builder")
    parser.add_argument("--pet-id", required=True, choices=sorted(HD_PROFILES))
    parser.add_argument("--spec", required=True, help="Path to base pet_spec.yaml (or pet_spec_hd24.yaml)")
    parser.add_argument("--voice-dir", type=Path, help="Require and validate voice.json and its WAV clips before building")
    parser.add_argument("--tiers", default="standard,hd,uhd", help="Comma-separated tiers: standard,hd,uhd")
    parser.add_argument("--work-root", default="/content/work", help="Working cache root")
    parser.add_argument("--out-zip-dir", default="/content/out_zips", help="Output zip directory")
    parser.add_argument("--gimm-root", default="/content/GIMM-VFI", help="Path to cloned GIMM-VFI repo")
    parser.add_argument("--max-height", type=int, default=2048, help="Max extracted/SR video height (default 2048 for UHD)")
    parser.add_argument("--sr-min-height", type=int, default=2000, help="Run RealESRGAN_x2plus on videos with height < this (0 to disable)")
    parser.add_argument("--sr-weights", default="/content/RealESRGAN_x2plus.pth", help="Cache path for RealESRGAN_x2plus.pth")
    parser.add_argument("--birefnet-batch", type=int, default=0, help="BiRefNet FP16 batch size (0=auto: 4 on >=32GB VRAM else 1)")
    parser.add_argument("--cleanup-intermediates", action="store_true", help="Delete sr_raw/<act> and vfi_rgb/<act> right after downstream phase completes")
    parser.add_argument("--vfi-ds", type=float, default=0.5, help="GIMM-VFI flow downscale factor")
    parser.add_argument("--gpu-only", action="store_true", help="Run only Phases 0.5/1/2 (GPU) and stop before Phase 3 CPU packing")
    parser.add_argument("--pack-only", action="store_true", help="Run only Phase 3 CPU packing from existing action_plans.json and matted/ cache (zero GPU/torch needed)")
    args = parser.parse_args()

    if args.gpu_only and args.pack_only:
        parser.error("--gpu-only and --pack-only are mutually exclusive")

    tiers = [t.strip().lower() for t in args.tiers.split(",") if t.strip()]
    if not tiers or set(tiers) - {"standard", "hd", "uhd"} or len(set(tiers)) != len(tiers):
        parser.error("--tiers must list distinct standard, hd or uhd tiers")
    spec_path = Path(args.spec).resolve()
    raw_spec_data = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    base_spec = load_spec(spec_path)
    if args.voice_dir is not None:
        try:
            voice = load_voice_pack_for_actions(
                args.voice_dir,
                forms=set(base_spec.forms) if base_spec.forms is not None else {base_spec.default_form},
                actions={act.name for act in base_spec.actions},
                finite_interactions={
                    act.name for act in base_spec.actions if act.role == "interaction" and not act.loop
                },
            )
        except (OSError, ValueError) as exc:
            parser.error(f"--voice-dir {args.voice_dir}: {exc}")
        if voice is None:
            parser.error(f"--voice-dir {args.voice_dir}: missing voice.json")
        print(f"[Voice] Validated {len(voice.clips)} clips in {args.voice_dir}", flush=True)

    work_dir = Path(args.work_root) / args.pet_id
    out_zip_dir = Path(args.out_zip_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    out_zip_dir.mkdir(parents=True, exist_ok=True)

    t_all = time.time()
    print(
        f"================ COLAB AI-SR + VFI-60 + BIREFNET BUILD: {args.pet_id} ({','.join(tiers)}) "
        f"max_h={args.max_height} sr_min_h={args.sr_min_height} ================",
        flush=True,
    )
    if args.pack_only:
        action_plans, matted_by_action, ref_matte_path = _load_pack_only_cache(
            args.pet_id, base_spec, raw_spec_data, tiers, work_dir,
            max_height=args.max_height, sr_min_height=args.sr_min_height,
            vfi_ds=args.vfi_ds, birefnet_batch=args.birefnet_batch,
        )
    else:
        sr_dirs = _run_phase05_super_res(
            args.pet_id,
            base_spec,
            raw_spec_data,
            tiers,
            work_dir,
            max_height=args.max_height,
            sr_min_height=args.sr_min_height,
            sr_weights_path=Path(args.sr_weights),
            vfi_ds=args.vfi_ds,
            birefnet_batch=args.birefnet_batch,
        )
        action_plans = _run_phase1_vfi(
            args.pet_id,
            base_spec,
            raw_spec_data,
            tiers,
            work_dir,
            Path(args.gimm_root),
            max_height=args.max_height,
            vfi_ds=args.vfi_ds,
            sr_dirs=sr_dirs,
            sr_min_height=args.sr_min_height,
            birefnet_batch=args.birefnet_batch,
            cleanup_intermediates=args.cleanup_intermediates,
        )
        matted_by_action, ref_matte_path = _run_phase2_birefnet(
            base_spec,
            action_plans,
            work_dir,
            birefnet_batch=args.birefnet_batch,
            cleanup_intermediates=args.cleanup_intermediates,
        )
        if args.gpu_only:
            print(
                f"\n================ GPU PHASES COMPLETE ({args.pet_id}) in {(time.time() - t_all)/60:.1f} min ================\n",
                flush=True,
            )
            return 0
    summary = _run_phase3_pack_all(
        args.pet_id,
        spec_path,
        raw_spec_data,
        tiers,
        action_plans,
        matted_by_action,
        ref_matte_path,
        work_dir,
        out_zip_dir, args.voice_dir,
    )
    print(
        f"\n================ ALL DONE ({args.pet_id}) in {(time.time() - t_all)/60:.1f} min ================\n"
        + json.dumps(summary, ensure_ascii=False, indent=2),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
