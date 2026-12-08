"""Unified Google Colab L4/A100 60 FPS GIMM-VFI-R-P + BiRefNet_HR-matting + Multi-Tier Pack Builder.

Runs in 3 serialized GPU/CPU phases so 24 GB VRAM (NVIDIA L4) has huge headroom:
  Phase 1: GIMM-VFI-R-P (FP16, ds_factor=0.5) 24 FPS -> 60 FPS continuous interpolation on 1440p studio plates.
  Phase 2: BiRefNet_HR-matting (FP16, 2048x1152) in-process GPU matting + 8-thread CPU optical FX rescue.
  Phase 3: FrameAligner + pack_and_verify for all requested tiers (standard / hd 24fps / uhd 60fps),
           generating rowStrips-sharded WebP atlases, synced 48 kHz action audio, dual-backdrop QA sheets,
           60fps VFI motion strips, and clean distribution ZIP archives.
"""

from __future__ import annotations

import argparse
from concurrent.futures import Future, ThreadPoolExecutor
import copy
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
    HD_PROFILES, UHD_PROFILES, _expand_sample_frames, _frame_boundaries, _require_pack_qa,
    _rescale_events, _sixty_fps_durations, _write_hd_archive, package_hd_zip,
)
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.music_pack import load_music_pack
from shiyi_desktop_pet.voice_pack import load_voice_pack
from tools.pet_pipeline.align import (
    AlignedAction,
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


def _plan_action_tiers(
    pet_id: str,
    act_dict: dict[str, Any],
    n_raw: int,
    tiers: list[str],
) -> dict[str, dict[str, Any]]:
    """Compute exact target frame counts, timings, and continuous source positions per tier."""
    old_fc = int(act_dict.get("frame_count", 16))
    old_ms = act_dict.get("frame_ms", 120)
    old_durs = act_dict.get("frame_durations")
    old_samples = act_dict.get("sample_frames")
    loop_close = bool(act_dict.get("loop_close", True))
    has_pose_fit = act_dict.get("end_pose_fit") is not None or act_dict.get("start_pose_fit") is not None

    if old_samples and (min(old_samples) < 0 or max(old_samples) >= n_raw):
        raise ValueError("sample_frames outside trimmed source frames")
    plans: dict[str, dict[str, Any]] = {}

    # 1) Standard tier (exact base pet_spec.yaml)
    if "standard" in tiers:
        if old_samples:
            std_pos = [float(min(int(s), n_raw - 1)) for s in old_samples]
        else:
            idx = np.linspace(0, n_raw - 1, old_fc, endpoint=not (loop_close and n_raw > old_fc))
            std_pos = [float(round(x)) for x in idx]
        plans["standard"] = {
            "frame_count": len(std_pos),
            "frame_ms": int(old_ms) if old_ms is not None else None,
            "frame_durations": list(old_durs) if old_durs is not None else None,
            "positions": std_pos,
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
            desired_fc = round(total_ms / hd_target_ms)
            new_fc = max(old_fc, min(hd_max_fc, n_raw, desired_fc))
            new_ms = max(16, round(total_ms / new_fc))
            idx = np.linspace(0, n_raw - 1, new_fc, endpoint=not (loop_close and n_raw > new_fc))
            hd_pos = [float(round(x)) for x in idx]
            plans["hd"] = {
                "frame_count": new_fc,
                "frame_ms": new_ms,
                "frame_durations": None,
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
        elif old_durs is not None:
            # Double burstMove frame count into smooth 60 FPS (~17-21ms per frame)
            new_durs: list[int] = []
            for d in old_durs:
                d_int = int(d)
                if d_int >= 32:
                    a = max(16, d_int // 2)
                    b = max(16, d_int - a)
                    new_durs.extend([a, b])
                else:
                    new_durs.append(max(16, d_int))
            new_fc = len(new_durs)
            anchors = old_samples or [
                round(value) for value in np.linspace(0, n_raw - 1, old_fc, endpoint=not (loop_close and n_raw > old_fc))
            ]
            uhd_pos = []
            for index, anchor in enumerate(anchors):
                uhd_pos.append(float(anchor))
                if old_durs[index] >= 32:
                    following = anchors[index + 1] if index + 1 < old_fc else n_raw - 1
                    uhd_pos.append((anchor + following) / 2)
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
            total_ms = old_fc * old_ms_int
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
        if old_durs and tier == "uhd" and count != old_fc:
            bounds = [0]
            for duration in old_durs:
                bounds.append(bounds[-1] + (2 if duration >= 32 else 1))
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
            result_path="/tmp/gimm_vfi_work",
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
) -> dict[str, dict[str, Any]]:
    import torch

    plan_file = work_dir / "action_plans.json"
    vfi_root = work_dir / "vfi_rgb"
    vfi_root.mkdir(parents=True, exist_ok=True)

    direct_actions = [act for act in base_spec.actions if act.video is not None]
    action_plans: dict[str, dict[str, Any]] = {}
    if plan_file.is_file():
        action_plans = json.loads(plan_file.read_text(encoding="utf-8"))

    vfi_model = None
    InputPadder = None
    io_pool = ThreadPoolExecutor(max_workers=6)
    t_phase = time.time()

    try:
        for idx, act in enumerate(direct_actions, start=1):
            act_dir = vfi_root / act.name
            done_marker = act_dir / "_done.json"
            info = act.video.stat()
            source_key = [str(act.video), info.st_size, info.st_mtime_ns, raw_spec_data["actions"][act.name],
                          max_height, vfi_ds, 2]
            # Normalize mapping keys for round-tripping through JSON.
            source_key = sha256(json.dumps(source_key, default=str).encode()).hexdigest()
            if (done_marker.is_file() and act.name in action_plans
                    and action_plans[act.name].get("source_key") == source_key
                    and set(action_plans[act.name]["tiers"]) == set(tiers)):
                saved_n = action_plans[act.name]["pool_count"]
                if all((act_dir / f"f_{i:04d}.png").is_file() for i in range(saved_n)):
                    print(f"[Phase1 VFI {idx:02d}/{len(direct_actions)}] {act.name}: CACHED ({saved_n} frames)", flush=True)
                    continue

            t0 = time.time()
            raw_dir = work_dir / "_tmp_raw" / act.name
            if raw_dir.exists():
                shutil.rmtree(raw_dir)
            raw_paths = _extract_raw_24fps(
                act.video,
                raw_dir,
                trim_start_sec=act.trim_start_sec,
                trim_end_sec=act.trim_end_sec,
                max_height=max_height,
            )
            n_raw = len(raw_paths)
            act_dict = raw_spec_data["actions"][act.name]
            tier_plans = _plan_action_tiers(pet_id, act_dict, n_raw, tiers)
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

            shutil.rmtree(raw_dir, ignore_errors=True)
            done_marker.write_text(
                json.dumps({"pool_count": len(master_pos), "raw_count": n_raw, "interp_count": interp_count}),
                encoding="utf-8",
            )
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
) -> tuple[dict[str, list[Path]], Path | None]:
    import torch
    from transformers import AutoModelForImageSegmentation

    vfi_root = work_dir / "vfi_rgb"
    matte_root = work_dir / "matted"
    matte_root.mkdir(parents=True, exist_ok=True)

    direct_actions = [act for act in base_spec.actions if act.video is not None]
    mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
    std = np.array([0.229, 0.224, 0.225], dtype=np.float32)

    bm = None

    def _ensure_birefnet():
        nonlocal bm
        if bm is None:
            print("[Phase2 BiRefNet] Loading ZhengPeng7/BiRefNet_HR-matting FP16 on CUDA...", flush=True)
            bm = (
                AutoModelForImageSegmentation.from_pretrained(
                    "ZhengPeng7/BiRefNet_HR-matting", trust_remote_code=True
                )
                .to("cuda", dtype=torch.float16)
                .eval()
            )
        return bm

    def _predict_alpha_u8(rgb_pil: Image.Image) -> np.ndarray:
        model = _ensure_birefnet()
        orig_size = rgb_pil.size
        th, tw = _target_birefnet_size(*orig_size)
        resized = rgb_pil.resize((tw, th), Image.Resampling.BILINEAR)
        arr = (np.asarray(resized, dtype=np.float32) / 255.0 - mean) / std
        inp = torch.from_numpy(arr).permute(2, 0, 1).unsqueeze(0).to("cuda", dtype=torch.float16)
        with torch.inference_mode():
            alpha = model(inp)[-1].sigmoid()[0, 0].float().cpu().numpy()
        del inp
        alpha = cv2.resize(alpha, orig_size, interpolation=cv2.INTER_LINEAR)
        return np.clip(alpha * 255.0, 0.0, 255.0).astype(np.uint8)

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
            if not ref_matte_path.is_file():
                with Image.open(base_spec.reference_image) as ref_im:
                    ref_rgb = ref_im.convert("RGB")
                ref_alpha = _predict_alpha_u8(ref_rgb)
                ref_rgba = compose_birefnet_matte(
                    ref_rgb, ref_alpha, corner_zero_px=base_spec.matting.corner_zero_px
                )
                ref_rgba.save(ref_matte_path, compress_level=1)
                print(f"[Phase2 BiRefNet] Matted canonical master -> {ref_matte_path.name}", flush=True)

        for idx, act in enumerate(direct_actions, start=1):
            plan = action_plans[act.name]
            n_frames = plan["pool_count"]
            act_vfi_dir = vfi_root / act.name
            act_matte_dir = matte_root / act.name
            done_marker = act_matte_dir / "_done.json"
            out_paths = [act_matte_dir / f"m_{i:04d}.png" for i in range(n_frames)]

            fingerprint = sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
            if (done_marker.is_file() and done_marker.read_text() == fingerprint
                    and all(p.is_file() for p in out_paths)):
                matted_by_action[act.name] = out_paths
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

                for i in range(n_frames):
                    with Image.open(act_vfi_dir / f"f_{i:04d}.png") as im:
                        rgb_img = im.convert("RGB")
                    alpha_u8 = _predict_alpha_u8(rgb_img)
                    f_reg = remapped_glow.get(i, ())
                    futures.append(cpu_pool.submit(_post_and_save, i, rgb_img, alpha_u8, out_paths[i], f_reg))
                    # Bound in-flight RAM to max 16 full-res images
                    if len(futures) >= 16:
                        futures.pop(0).result()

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

            done_marker.write_text(fingerprint, encoding="utf-8")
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


def _matte_images_stream(
    paths: list[Path],
    fx_edge_feather: tuple[float, float] | None = None,
    end_pose_fit: EndPoseFit | None = None,
    start_pose_fit: EndPoseFit | None = None,
):
    for index, path in enumerate(paths):
        with Image.open(path) as frame:
            matte = frame.convert("RGBA")
            if fx_edge_feather is not None:
                matte = feather_effect_edges(matte, fx_edge_feather)
            if start_pose_fit is not None:
                reverse_index = start_pose_fit.start_frame + start_pose_fit.settle_frame - index
                matte = fit_end_pose(matte, reverse_index, start_pose_fit)
            if end_pose_fit is not None:
                matte = fit_end_pose(matte, index, end_pose_fit)
            yield matte


def _build_tier_spec(
    pet_id: str,
    tier: str,
    base_spec_path: Path,
    raw_spec_data: dict[str, Any],
    action_plans: dict[str, dict[str, Any]],
    out_dir: Path,
) -> PetSpec:
    data = copy.deepcopy(raw_spec_data)
    data["output_dir"] = str(out_dir)

    if tier in ("hd", "uhd"):
        prof = HD_PROFILES[pet_id] if tier == "hd" else UHD_PROFILES[pet_id]
        ratio = float(prof["pixel_ratio"])
        atlas = data.setdefault("atlas", {})
        atlas["cell_width"] = int(prof["cell_width"])
        atlas["cell_height"] = int(prof["cell_height"])
        atlas["columns_per_row"] = int(prof["columns_per_row"])
        atlas["max_rows_per_atlas"] = int(prof["max_rows_per_atlas"])
        atlas["webp_quality"] = int(prof["webp_quality"])
        atlas["webp_lossless"] = False
        atlas["pixel_ratio"] = ratio
        atlas["row_strips"] = True  # Always shard HD & UHD into per-row WebP strips!
        atlas["highres_preview_size"] = [int(prof["cell_width"]), int(prof["cell_height"])]

        align = data.setdefault("align", {})
        for key in ("top_margin_px", "bottom_margin_px", "side_margin_px"):
            if key in align:
                align[key] = max(2, round(int(align[key]) * ratio))

        qa = data.setdefault("qa", {})
        for key in ("max_footline_drift_px", "max_anchor_x_drift_px"):
            if key in qa:
                qa[key] = round(float(qa[key]) * ratio * 1.25, 2)

    actions = data.get("actions", {})
    if tier in ("hd", "uhd"):
        for act in actions.values():
            if isinstance(act, dict) and act.get("cell_size"):
                w_raw, h_raw = act["cell_size"]
                act["cell_size"] = [round(int(w_raw) * ratio), round(int(h_raw) * ratio)]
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

    tier_yaml = base_spec_path.parent / f"_colab_{pet_id}_{tier}.yaml"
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

        aligned: dict[str, AlignedAction] = {}
        body_paths: dict[str, list[Path]] = {}
        for act in tier_spec.actions:
            paths = tier_matted.get(act.name)
            if paths is None:
                continue
            if tier_spec.is_overlay_action(act):
                aligned[act.name] = align_overlay_action(
                    _matte_images_stream(paths, act.fx_edge_feather, act.end_pose_fit, act.start_pose_fit),
                    (tier_spec.atlas.cell_width, tier_spec.atlas.cell_height),
                    tier_spec.atlas.highres_preview_size,
                )
            else:
                body_paths[act.name] = paths

        if body_paths:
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
            for act in tier_spec.actions:
                if act.name in body_paths:
                    stream = _matte_images_stream(
                        body_paths[act.name], act.fx_edge_feather, act.end_pose_fit, act.start_pose_fit
                    )
                    if act.cell_size is not None:
                        aligned[act.name] = aligner.align_wide_action(
                            stream,
                            act.cell_size,
                            allow_vertical_motion=True,
                            stabilize_body_motion=act.stabilize_body_motion,
                            moving_body=act.role == "move",
                        )
                    else:
                        aligned[act.name] = aligner.align_action(
                            stream,
                            allow_vertical_motion=act.allow_vertical_motion,
                            planted_foot_region=act.planted_foot_region,
                            stabilize_body_motion=act.stabilize_body_motion,
                            moving_body=act.role == "move",
                        )

        for act in tier_spec.actions:
            if act.warm_rgb_gain is not None and act.name in aligned:
                aligned[act.name] = aligned[act.name].with_warm_rgb_gain(
                    act.warm_rgb_gain, act.warm_rgb_gain_end
                )

        for act in tier_spec.actions:
            if act.name in aligned:
                continue
            if act.copy_from:
                src = aligned[act.copy_from]
                aligned[act.name] = src.mirrored() if act.flip_horizontal else src
            elif act.mirror_of:
                aligned[act.name] = aligned[act.mirror_of].mirrored()

        report = pack_and_verify(tier_spec, aligned, skip_previews=True)
        _require_pack_qa(report)
        _render_dual_backdrop_qa(pet_id, tier, aligned, qa_dir)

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
            meta = {"pet_id": pet_id, "tier": tier, "filename": zip_name, "sha256": digest,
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
        del aligned
        gc.collect()

    (qa_dir / f"{pet_id}_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _zip_directory(qa_dir, out_zip_dir / f"{pet_id}-qa.zip", f"{pet_id}-qa")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Colab 60 FPS GIMM-VFI-R-P + BiRefNet_HR-matting multi-tier builder")
    parser.add_argument("--pet-id", required=True, choices=sorted(HD_PROFILES))
    parser.add_argument("--spec", required=True, help="Path to base pet_spec.yaml")
    parser.add_argument("--voice-dir", type=Path, help="Source directory containing voice.json and WAV clips")
    parser.add_argument("--tiers", default="standard,hd,uhd", help="Comma-separated tiers: standard,hd,uhd")
    parser.add_argument("--work-root", default="/content/work", help="Working cache root")
    parser.add_argument("--out-zip-dir", default="/content/out_zips", help="Output zip directory")
    parser.add_argument("--gimm-root", default="/content/GIMM-VFI", help="Path to cloned GIMM-VFI repo")
    parser.add_argument("--max-height", type=int, default=1440, help="Max extracted video height")
    parser.add_argument("--vfi-ds", type=float, default=0.5, help="GIMM-VFI flow downscale factor")
    args = parser.parse_args()

    tiers = [t.strip().lower() for t in args.tiers.split(",") if t.strip()]
    if not tiers or set(tiers) - {"standard", "hd", "uhd"} or len(set(tiers)) != len(tiers):
        parser.error("--tiers must list distinct standard, hd or uhd tiers")
    spec_path = Path(args.spec).resolve()
    raw_spec_data = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    base_spec = load_spec(spec_path)
    work_dir = Path(args.work_root) / args.pet_id
    out_zip_dir = Path(args.out_zip_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    out_zip_dir.mkdir(parents=True, exist_ok=True)

    t_all = time.time()
    print(f"================ COLAB VFI-60 + BIREFNET BUILD: {args.pet_id} ({','.join(tiers)}) ================", flush=True)
    action_plans = _run_phase1_vfi(
        args.pet_id,
        base_spec,
        raw_spec_data,
        tiers,
        work_dir,
        Path(args.gimm_root),
        max_height=args.max_height,
        vfi_ds=args.vfi_ds,
    )
    matted_by_action, ref_matte_path = _run_phase2_birefnet(base_spec, action_plans, work_dir)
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
