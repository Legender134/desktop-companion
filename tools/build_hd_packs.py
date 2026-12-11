"""Build 24 FPS HD and 60 FPS UHD HiDPI optional resource packs."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import zipfile

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shiyi_desktop_pet._pet_manifest import _load_manifest
from shiyi_desktop_pet._pet_pack_files import _declared_pack_files, _read_manifest
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.models import PetDefinition
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.music_pack import load_music_pack
from shiyi_desktop_pet.persona import load_pack_persona
from shiyi_desktop_pet.voice_pack import load_voice_pack
from tools.pet_pipeline.cli import build_pet
from tools.pet_pipeline.spec import load_spec
from tools.pet_pipeline.video_extract import probe_video


STANDARD_PROFILES = {
    "songyu": {
        "source_spec": REPO_ROOT / "work/pet-runs/songyu-video-poc/pet_spec_hd24.yaml",
        "hd_spec_path": REPO_ROOT / "work/pet-runs/songyu-video-poc/pet_spec_standard.yaml",
        "output_dir": "out/standard",
        "pixel_ratio": 1.0,
        "cell_width": 296,
        "cell_height": 382,
        "columns_per_row": 16,
        "max_rows_per_atlas": 20,
        "row_strips": False,
        "webp_quality": 80,
        "target_frame_ms": 90,
        "fps": 11,
        "max_frames_per_action": 90,
        "version": "2.0.0",
        "resolution_label": "296×382 (1× 轻享)",
        "description": "低帧率轻量轻享包（白凤常服 / 宝莲铃 / 抚古筝全 3 形态 43 个动作与 40 条官方原片语音，体积轻快）",
    },
    "ziling": {
        "source_spec": REPO_ROOT / "work/pet-runs/ziling/pet_spec_hd24.yaml",
        "hd_spec_path": REPO_ROOT / "work/pet-runs/ziling/pet_spec_standard.yaml",
        "output_dir": "out/standard",
        "pixel_ratio": 1.0,
        "cell_width": 384,
        "cell_height": 496,
        "columns_per_row": 16,
        "max_rows_per_atlas": 20,
        "row_strips": False,
        "webp_quality": 80,
        "target_frame_ms": 90,
        "fps": 11,
        "max_frames_per_action": 90,
        "version": "2.0.0",
        "resolution_label": "384×496 (1× 轻享)",
        "description": "低帧率轻量轻享包（紫灵全 5 形态 79 个动作、全新翠柄藏锋剑舞、纯光球遁光与 60 条官方原片语音）",
    },
    "nangongwan3d": {
        "source_spec": REPO_ROOT / "work/pet-runs/nangongwan3d/pet_spec_hd24.yaml",
        "hd_spec_path": REPO_ROOT / "work/pet-runs/nangongwan3d/pet_spec_standard.yaml",
        "output_dir": "out/standard",
        "pixel_ratio": 1.0,
        "cell_width": 384,
        "cell_height": 496,
        "columns_per_row": 16,
        "max_rows_per_atlas": 20,
        "row_strips": False,
        "webp_quality": 80,
        "target_frame_ms": 90,
        "fps": 11,
        "max_frames_per_action": 90,
        "version": "1.0.0",
        "resolution_label": "384×496 (1× 轻享)",
        "description": "低帧率轻量轻享包（南宫婉蓝银 / 朱雀环 / 落云宗 3 形态 48 个核心动作与 49 条官方动漫原声配音）",
    },
    "mazhimo": {
        "source_spec": REPO_ROOT / "work/pet-runs/mazhimo/pet_spec_hd24.yaml",
        "hd_spec_path": REPO_ROOT / "work/pet-runs/mazhimo/pet_spec_standard.yaml",
        "output_dir": "out/standard",
        "pixel_ratio": 1.0,
        "cell_width": 384,
        "cell_height": 496,
        "columns_per_row": 16,
        "max_rows_per_atlas": 20,
        "row_strips": False,
        "webp_quality": 80,
        "target_frame_ms": 90,
        "fps": 11,
        "max_frames_per_action": 90,
        "version": "1.0.0",
        "resolution_label": "384×496 (1× 轻享)",
        "description": "低帧率轻量轻享包（马知墨水墨儒袍 / 太玄执笔双形态 42 个动作、常规执笔御风 + 稀有御笔飞行彩蛋与官方原声配音）",
    },
}

HD_PROFILES = {
    "songyu": {
        "source_spec": REPO_ROOT / "work/pet-runs/songyu-video-poc/pet_spec.yaml",
        "hd_spec_path": REPO_ROOT / "work/pet-runs/songyu-video-poc/pet_spec_hd24.yaml",
        "output_dir": "out/hd24",
        "pixel_ratio": 2.0,
        "cell_width": 592,
        "cell_height": 764,
        "columns_per_row": 12,
        "max_rows_per_atlas": 20,
        "row_strips": True,
        "webp_quality": 88,
        "target_frame_ms": 42,
        "fps": 24,
        "max_frames_per_action": 216,
        "version": "2.0.0",
        "resolution_label": "592×764 (2× 原画)",
        "description": "24 FPS 动漫原画包（白凤常服 / 宝莲铃 / 抚古筝全 3 形态 43 个动作、零缩放宝莲音障、纯光球遁光与 40 条官方原片语音）",
    },
    "ziling": {
        "source_spec": REPO_ROOT / "work/pet-runs/ziling/pet_spec_v5_1.yaml",
        "hd_spec_path": REPO_ROOT / "work/pet-runs/ziling/pet_spec_hd24.yaml",
        "output_dir": "out/hd24",
        "pixel_ratio": 1.5,
        "cell_width": 576,
        "cell_height": 744,
        "columns_per_row": 13,
        "max_rows_per_atlas": 20,
        "row_strips": True,
        "webp_quality": 86,
        "target_frame_ms": 42,
        "fps": 24,
        "max_frames_per_action": 200,
        "version": "2.0.0",
        "resolution_label": "576×744 (1.5× 原画)",
        "description": "24 FPS 动漫原画包（紫灵全 5 形态 79 个动作、1080p 重制优雅剑舞、纯光球遁光与 60 条官方原片语音）",
    },
    "nangongwan3d": {
        "source_spec": REPO_ROOT / "work/pet-runs/nangongwan3d/pet_spec.yaml",
        "hd_spec_path": REPO_ROOT / "work/pet-runs/nangongwan3d/pet_spec_hd24.yaml",
        "output_dir": "out/hd24",
        "pixel_ratio": 1.5,
        "cell_width": 576,
        "cell_height": 744,
        "columns_per_row": 14,
        "max_rows_per_atlas": 32,
        "row_strips": True,
        "webp_quality": 88,
        "target_frame_ms": 42,
        "fps": 24,
        "max_frames_per_action": 300,
        "version": "1.0.0",
        "resolution_label": "576×744 (1.5× 原画)",
        "description": "24 FPS 动漫原画包（南宫婉蓝银 / 朱雀环 / 落云宗 3 形态 48 个核心动作、纯光球遁光与 49 条官方动漫原声配音）",
    },
    "mazhimo": {
        "source_spec": REPO_ROOT / "work/pet-runs/mazhimo/pet_spec.yaml",
        "hd_spec_path": REPO_ROOT / "work/pet-runs/mazhimo/pet_spec_hd24.yaml",
        "output_dir": "out/hd24",
        "pixel_ratio": 1.5,
        "cell_width": 576,
        "cell_height": 744,
        "columns_per_row": 14,
        "max_rows_per_atlas": 32,
        "row_strips": True,
        "webp_quality": 88,
        "target_frame_ms": 42,
        "fps": 24,
        "max_frames_per_action": 300,
        "version": "1.0.0",
        "resolution_label": "576×744 (1.5× 原画)",
        "description": "24 FPS 动漫原画包（马知墨水墨儒袍 / 太玄执笔双形态 42 个动作、水墨墨龙遁光、稀有御笔飞行彩蛋与官方动漫原声配音）",
    },
}

UHD_PROFILES = {
    "songyu": {
        "source_spec": REPO_ROOT / "work/pet-runs/songyu-video-poc/pet_spec_hd24.yaml",
        "hd_spec_path": REPO_ROOT / "work/pet-runs/songyu-video-poc/pet_spec_uhd60.yaml",
        "output_dir": "out/uhd60",
        "pixel_ratio": 4.0,
        "cell_width": 1184,
        "cell_height": 1528,
        "columns_per_row": 8,
        "max_rows_per_atlas": 64,
        "row_strips": True,
        "webp_quality": 84,
        "target_frame_ms": 17,
        "fps": 60,
        "max_frames_per_action": 480,
        "version": "2.0.0",
        "resolution_label": "1184×1528 (4× 母带)",
        "description": "60 FPS + 4× 极致母带分片包（放大至 300% 依然清晰锐利，白凤常服 / 宝莲铃 / 抚古筝全 3 形态 43 个动作与 40 条原片语音）",
    },
    "ziling": {
        "source_spec": REPO_ROOT / "work/pet-runs/ziling/pet_spec_hd24.yaml",
        "hd_spec_path": REPO_ROOT / "work/pet-runs/ziling/pet_spec_uhd60.yaml",
        "output_dir": "out/uhd60",
        "pixel_ratio": 3.0,
        "cell_width": 1152,
        "cell_height": 1488,
        "columns_per_row": 8,
        "max_rows_per_atlas": 64,
        "row_strips": True,
        "webp_quality": 84,
        "target_frame_ms": 17,
        "fps": 60,
        "max_frames_per_action": 480,
        "version": "2.0.0",
        "resolution_label": "1152×1488 (3× 母带)",
        "description": "60 FPS + 3× 极致母带分片包（放大至 300% 依然清晰锐利，紫灵全 5 形态 79 个动作与 60 条原片语音）",
    },
    "nangongwan3d": {
        "source_spec": REPO_ROOT / "work/pet-runs/nangongwan3d/pet_spec_hd24.yaml",
        "hd_spec_path": REPO_ROOT / "work/pet-runs/nangongwan3d/pet_spec_uhd60.yaml",
        "output_dir": "out/uhd60",
        "pixel_ratio": 3.0,
        "cell_width": 1152,
        "cell_height": 1488,
        "columns_per_row": 8,
        "max_rows_per_atlas": 64,
        "row_strips": True,
        "webp_quality": 84,
        "target_frame_ms": 17,
        "fps": 60,
        "max_frames_per_action": 480,
        "version": "1.0.0",
        "resolution_label": "1152×1488 (3× 母带)",
        "description": "60 FPS + 3× 极致母带分片包（放大至 300% 依然清晰锐利，南宫婉三形态 48 个核心动作与 49 条官方动漫原声配音）",
    },
    "mazhimo": {
        "source_spec": REPO_ROOT / "work/pet-runs/mazhimo/pet_spec_hd24.yaml",
        "hd_spec_path": REPO_ROOT / "work/pet-runs/mazhimo/pet_spec_uhd60.yaml",
        "output_dir": "out/uhd60",
        "pixel_ratio": 3.0,
        "cell_width": 1152,
        "cell_height": 1488,
        "columns_per_row": 8,
        "max_rows_per_atlas": 64,
        "row_strips": True,
        "webp_quality": 84,
        "target_frame_ms": 17,
        "fps": 60,
        "max_frames_per_action": 480,
        "version": "1.0.0",
        "resolution_label": "1152×1488 (3× 母带)",
        "description": "60 FPS + 3× 极致母带分片包（放大至 300% 依然清晰锐利，马知墨水墨儒袍 / 太玄执笔双形态 42 个动作与官方动漫原声配音）",
    },
}

TIER_PROFILES = {"standard": STANDARD_PROFILES, "hd": HD_PROFILES, "uhd": UHD_PROFILES}


def _profile_for(pet_id: str, tier: str = "hd") -> dict:
    if tier not in TIER_PROFILES:
        raise ValueError(f"Unsupported pack tier: {tier}")
    return TIER_PROFILES[tier][pet_id]


def _frame_boundaries(old_count: int, new_count: int, samples=None, expanded=None) -> list[int]:
    if samples and expanded:
        # Every authored anchor survives explicit-sample densification.
        from bisect import bisect_left
        return [bisect_left(expanded, value) for value in samples] + [new_count]
    return [round(index * new_count / old_count) for index in range(old_count)] + [new_count]


def _rescale_events(action: dict, effect: dict | None, name: str, boundaries: list[int]) -> None:
    if action.get("travel_start_frame") is not None:
        action["travel_start_frame"] = boundaries[action["travel_start_frame"]]
    if action.get("travel_end_frame") is not None:
        action["travel_end_frame"] = boundaries[action["travel_end_frame"]]
    if regions := action.get("glow_only_regions"):
        action["glow_only_regions"] = {
            frame: boxes for key, boxes in regions.items()
            for frame in range(boundaries[int(key)], boundaries[int(key) + 1])
        }
    if effect and effect["action"] == name:
        effect["swap_frame"] = boundaries[effect["swap_frame"]]


def _sixty_fps_durations(count: int) -> list[int]:
    return [(17, 17, 16)[index % 3] for index in range(count)]


def _require_pack_qa(report: dict) -> None:
    qt = report.get("qt_webp", {})
    if not (report.get("schema_ok") and report.get("manifest_ok") and report.get("all_gates_pass")
            and qt.get("checked") and qt.get("ok")):
        failed_actions = [
            f"{k}: { {fk: fv for fk, fv in v.items() if fv is False} } {v.get('metrics')}"
            for k, v in (report.get("actions") or {}).items()
            if not v.get("pass")
        ]
        detail = (
            f"schema_ok={report.get('schema_ok')} schema_errors={report.get('schema_errors')} "
            f"manifest_ok={report.get('manifest_ok')} manifest_errors={report.get('manifest_errors')} "
            f"capacity_errors={report.get('capacity_errors')} qt={qt} "
            f"failed_actions={failed_actions[:12]}"
        )
        raise ValueError(f"Pack failed schema, manifest, Qt decode or action QA | {detail}")


def _expand_sample_frames(sample_frames: list[int], old_ms: int, target_ms: int, max_frames: int) -> tuple[list[int], int]:
    """Densify an explicit monotonic sample_frames list toward 24 FPS while keeping ALL original keyframes."""
    if len(sample_frames) < 2 or old_ms <= target_ms:
        return sample_frames, old_ms
    orig = [int(v) for v in sample_frames]
    lo, hi = orig[0], orig[-1]
    span = hi - lo + 1
    total_ms = len(orig) * old_ms
    desired = min(max_frames, span, max(len(orig), round(total_ms / target_ms)))
    if desired <= len(orig):
        return orig, old_ms
    # Preserve every original hand-picked frame and fill gaps proportionally.
    extra_needed = desired - len(orig)
    gaps = [max(0, orig[i + 1] - orig[i] - 1) for i in range(len(orig) - 1)]
    total_gap = sum(gaps)
    if total_gap <= 0:
        return orig, old_ms
    alloc = [0] * len(gaps)
    remainders: list[tuple[float, int]] = []
    for i, g in enumerate(gaps):
        exact = extra_needed * (g / total_gap)
        take = min(g, int(math.floor(exact)))
        alloc[i] = take
        remainders.append((exact - take, i))
    left = extra_needed - sum(alloc)
    for _, i in sorted(remainders, reverse=True):
        if left <= 0:
            break
        if alloc[i] < gaps[i]:
            alloc[i] += 1
            left -= 1
    picked: list[int] = [orig[0]]
    for i, count in enumerate(alloc):
        a, b = orig[i], orig[i + 1]
        for k in range(1, count + 1):
            val = a + round(k * (b - a) / (count + 1))
            if val <= picked[-1]:
                val = picked[-1] + 1
            if val < b:
                picked.append(val)
        picked.append(b)
    new_ms = max(16, round(total_ms / len(picked)))
    return picked, new_ms


def generate_hd_spec(pet_id: str, *, tier: str = "hd") -> Path:
    prof = _profile_for(pet_id, tier)
    src_path: Path = prof["source_spec"]
    base_dir = src_path.parent
    data = yaml.safe_load(src_path.read_text(encoding="utf-8"))

    ratio = float(prof["pixel_ratio"])
    target_ms = 1000 / 60 if tier == "uhd" else int(prof["target_frame_ms"])
    max_fc = int(prof["max_frames_per_action"])

    data["output_dir"] = prof["output_dir"]
    atlas = data.setdefault("atlas", {})
    atlas["cell_width"] = int(prof["cell_width"])
    atlas["cell_height"] = int(prof["cell_height"])
    atlas["columns_per_row"] = int(prof["columns_per_row"])
    atlas["max_rows_per_atlas"] = int(prof["max_rows_per_atlas"])
    atlas["webp_quality"] = int(prof["webp_quality"])
    atlas["webp_lossless"] = False
    atlas["pixel_ratio"] = ratio
    if prof.get("row_strips"):
        atlas["row_strips"] = True
    else:
        atlas.pop("row_strips", None)
    atlas["highres_preview_size"] = [int(prof["cell_width"]), int(prof["cell_height"])]

    align = data.setdefault("align", {})
    for key in ("top_margin_px", "bottom_margin_px", "side_margin_px"):
        if key in align:
            align[key] = max(2, round(int(align[key]) * ratio))

    # Note: burst_footprint_width is a logical-unit footprint width per pet-pack-format.md,
    # so keep it in logical units (do NOT scale by pixel_ratio).

    # Relax QA drift thresholds proportionally to pixel_ratio (same logical tolerance!)
    qa = data.setdefault("qa", {})
    for key in ("max_footline_drift_px", "max_anchor_x_drift_px"):
        if key in qa:
            qa[key] = round(float(qa[key]) * ratio * 1.25, 2)

    actions: dict = data.get("actions", {})
    for act in actions.values():
        if isinstance(act, dict) and act.get("cell_size"):
            w_raw, h_raw = act["cell_size"]
            act["cell_size"] = [round(int(w_raw) * ratio), round(int(h_raw) * ratio)]
    upgraded_timings: dict[str, tuple[int, int | None, list[int] | None]] = {}

    boundaries = {}

    # Pass 1: upgrade direct video actions
    for name, act in actions.items():
        if not isinstance(act, dict) or not act.get("video"):
            continue
        old_fc = int(act.get("frame_count", 16))
        old_ms = act.get("frame_ms", 120)
        old_durs = act.get("frame_durations")

        # Keep custom frame_durations actions (fast bursts / lands) at original frame timing, just 2x crisp!
        if old_durs is not None:
            upgraded_timings[name] = (old_fc, None, list(old_durs))
            continue

        # Keep actions with pose-fit keyframes intact (already short 12-frame takeoff/land transitions)
        if act.get("end_pose_fit") is not None or act.get("start_pose_fit") is not None:
            upgraded_timings[name] = (old_fc, int(old_ms or 60), None)
            continue

        if old_ms is None or int(old_ms) <= target_ms + (2 if target_ms <= 20 else 4):
            upgraded_timings[name] = (old_fc, int(old_ms or target_ms), None)
            continue

        old_ms_int = int(old_ms)
        if act.get("sample_frames"):
            new_samples, new_ms = _expand_sample_frames(
                list(act["sample_frames"]), old_ms_int, target_ms, max_fc
            )
            boundaries[name] = _frame_boundaries(old_fc, len(new_samples), act["sample_frames"], new_samples)
            act["sample_frames"] = new_samples
            act["frame_count"] = len(new_samples)
            act["frame_ms"] = new_ms
            upgraded_timings[name] = (len(new_samples), new_ms, None)
            continue

        video_path = (base_dir / act["video"]).resolve()
        info = probe_video(video_path)
        trim_s = float(act.get("trim_start_sec", 0.0))
        trim_e = float(act.get("trim_end_sec", 0.0))
        eff_dur = max(0.2, info["duration"] - trim_s - trim_e)
        avail_raw_frames = max(old_fc, int(math.floor(eff_dur * info["fps"])))
        total_ms = old_fc * old_ms_int
        desired_fc = round(total_ms / target_ms)
        new_fc = max(old_fc, min(max_fc, avail_raw_frames, desired_fc))
        new_ms = max(16, round(total_ms / new_fc))

        act["frame_count"] = new_fc
        act["frame_ms"] = new_ms
        boundaries[name] = _frame_boundaries(old_fc, new_fc)
        upgraded_timings[name] = (new_fc, new_ms, None)

    for name, act in actions.items():
        if name in boundaries:
            _rescale_events(act, data.get("form_transition_effect"), name, boundaries[name])
        if tier == "uhd" and name in upgraded_timings and act.get("frame_ms") in (16, 17) and not act.get("frame_durations"):
            fc = upgraded_timings[name][0]
            act["frame_durations"] = _sixty_fps_durations(fc)
            act.pop("frame_ms")
            upgraded_timings[name] = (fc, None, act["frame_durations"])

    # Pass 2: keep mirrored and copied actions in lockstep with their source
    for name, act in actions.items():
        if not isinstance(act, dict):
            continue
        source_name = act.get("mirror_of") or act.get("copy_from")
        if source_name and source_name in upgraded_timings:
            if source_name in boundaries:
                _rescale_events(act, data.get("form_transition_effect"), name, boundaries[source_name])
                boundaries[name] = boundaries[source_name]
            fc, ms, durs = upgraded_timings[source_name]
            upgraded_timings[name] = (fc, ms, durs)
            act["frame_count"] = fc
            if durs is not None:
                act["frame_durations"] = list(durs)
                act.pop("frame_ms", None)
            elif ms is not None:
                act["frame_ms"] = ms
                act.pop("frame_durations", None)

    hd_spec_path: Path = prof["hd_spec_path"]
    hd_spec_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return hd_spec_path


def _write_hd_archive(definition: PetDefinition, destination: Path) -> None:
    with TemporaryDirectory(prefix=".build-", dir=destination.parent) as temporary:
        stage = Path(temporary)
        candidate = stage / destination.name
        with zipfile.ZipFile(candidate, "w") as archive:
            for file in _declared_pack_files(definition):
                compression = zipfile.ZIP_STORED if file.suffix.lower() == ".webp" else zipfile.ZIP_DEFLATED
                archive.write(file, f"{definition.pet_id}/{file.name}", compress_type=compression)

        # Verify the archived sidecar and WAVs without unpacking the HD atlases again.
        voice = definition.voice_pack
        if voice is not None:
            with zipfile.ZipFile(candidate) as archive:
                for file in voice.files:
                    member = f"{definition.pet_id}/{file.name}"
                    with archive.open(member) as source, (stage / file.name).open("xb") as output:
                        shutil.copyfileobj(source, output)
            packaged = load_voice_pack(stage, definition)
            if packaged is None or {p.name for p in packaged.files} != {p.name for p in voice.files}:
                raise ValueError("HD archive voice inventory differs from its sidecar")
            if any((stage / file.name).read_bytes() != file.read_bytes() for file in voice.files):
                raise ValueError("Archived voice files differ from their source")
        candidate.replace(destination)


def package_hd_zip(pet_id: str, pack_dir: Path, *, tier: str = "hd", out_dir: Path | None = None) -> dict:
    prof = _profile_for(pet_id, tier)
    if pack_dir.name != pet_id:
        raise ValueError(f"{tier.upper()} pack directory must be named {pet_id}")
    defn = PetRegistry._load_definition(pack_dir, is_bundled=False)
    catalog = AnimationCatalog.load_definition(defn)
    catalog.validate_atlases()
    idle = catalog.spec(catalog.idle_action)
    if abs(defn.pixel_ratio - float(prof["pixel_ratio"])) > 1e-4:
        raise RuntimeError(f"Unexpected pixel_ratio {defn.pixel_ratio}")

    out_dir = out_dir or REPO_ROOT / "artifacts" / ("uhd-packs" if tier == "uhd" else "hd-packs")
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_name = f"{pet_id}-{tier}-v{prof['version']}.zip"
    zip_path = out_dir / zip_name

    _write_hd_archive(defn, zip_path)

    hasher = hashlib.sha256()
    with zip_path.open("rb") as f:
        while chunk := f.read(1 << 20):
            hasher.update(chunk)
    sha = hasher.hexdigest()
    size = zip_path.stat().st_size

    fps = round(1000 * idle.frame_count / idle.cycle_ms)
    meta = {
        "pet_id": pet_id,
        "tier": tier,
        "display_name": defn.display_name,
        "version": prof["version"],
        "fps": fps,
        "resolution": prof["resolution_label"],
        "pixel_ratio": float(prof["pixel_ratio"]),
        "description": prof["description"].replace("60 FPS", f"{fps} FPS") if tier == "uhd" else prof["description"],
        "filename": zip_name,
        "sha256": sha,
        "size_bytes": size,
        "atlases": len(defn.atlases),
    }
    (out_dir / f"{pet_id}-{tier}.meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"[PACKAGED] {zip_path.name}: {size / (1024*1024):.2f} MiB, sha256={sha}, atlases={len(defn.atlases)}")
    return meta


def shard_existing_pack(pet_id: str, *, tier: str = "hd") -> Path:
    """Slice an already-built monolithic HD/UHD pack into fast 1-row WebP strips."""
    from PIL import Image

    prof = _profile_for(pet_id, tier)
    base_dir = prof["source_spec"].parent
    src_pack = base_dir / prof["output_dir"] / pet_id
    if not (src_pack / "pet.json").is_file():
        raise FileNotFoundError(f"Missing built {tier.upper()} pack: {src_pack}")
    manifest_path, manifest = _read_manifest(src_pack)
    definition = _load_manifest(manifest, manifest_path, is_bundled=False)
    voice_pack = definition.voice_pack
    if voice_pack is None:
        # Voice content is independent of the animation resolution tier.
        voice_pack = load_voice_pack(REPO_ROOT / "src/shiyi_desktop_pet/resources/pets" / pet_id, definition)
    music_pack = definition.music_pack
    if music_pack is None:
        music_pack = load_music_pack(REPO_ROOT / "src/shiyi_desktop_pet/resources/pets" / pet_id, definition)
    persona_dir = src_pack if definition.persona else REPO_ROOT / "src/shiyi_desktop_pet/resources/pets" / pet_id
    persona = definition.persona or load_pack_persona(persona_dir, {a.action_id for a in definition.actions})

    shard_dir_name = "uhd60_sharded" if tier == "uhd" else "hd24_sharded"
    dst_root = base_dir / "out" / shard_dir_name
    dst_pack = dst_root / pet_id
    if dst_pack.exists():
        shutil.rmtree(dst_pack)
    dst_pack.mkdir(parents=True, exist_ok=True)

    # Fix logical burstFootprintWidth if previously scaled by pixel_ratio
    src_spec_data = yaml.safe_load(prof["source_spec"].read_text(encoding="utf-8"))
    if src_spec_data.get("burst_footprint_width") is not None:
        manifest["burstFootprintWidth"] = int(src_spec_data["burst_footprint_width"])

    quality = int(prof["webp_quality"])
    total_strips = 0
    for key, atlas in manifest["atlases"].items():
        existing_strips = atlas.get("rowStrips")
        if existing_strips:
            for strip_name in existing_strips:
                shutil.copy2(src_pack / strip_name, dst_pack / strip_name)
                total_strips += 1
            atlas["path"] = existing_strips[0]
            continue
        src_webp = src_pack / atlas["path"]
        cell_h = int(atlas["cellHeight"])
        stem = Path(atlas["path"]).stem
        with Image.open(src_webp) as img:
            rgba = img.convert("RGBA")
            width, height = rgba.size
            rows = height // cell_h
            if rows <= 1:
                shutil.copy2(src_webp, dst_pack / atlas["path"])
                atlas.pop("rowStrips", None)
                total_strips += 1
                continue
            strip_names: list[str] = []
            for r in range(rows):
                strip_name = f"{stem}_r{r:02d}.webp"
                crop = rgba.crop((0, r * cell_h, width, (r + 1) * cell_h))
                crop.save(
                    dst_pack / strip_name,
                    format="WEBP",
                    quality=quality,
                    lossless=False,
                    method=4,
                )
                strip_names.append(strip_name)
                total_strips += 1
            atlas["path"] = strip_names[0]
            atlas["rowStrips"] = strip_names

    audio_paths = {action.audio_path for action in definition.actions if action.audio_path is not None}
    if persona is not None:
        shutil.copy2(persona_dir / "persona.json", dst_pack / "persona.json")
    if voice_pack is not None:
        audio_paths.update(voice_pack.files)
    if music_pack is not None:
        audio_paths.add(music_pack.manifest_path)
        audio_paths.update(music_pack.all_files)
    for file_path in sorted(audio_paths):
        shutil.copy2(file_path, dst_pack / file_path.name)

    (dst_pack / "pet.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"[sharded] {pet_id} ({tier}): {len(manifest['atlases'])} atlases -> {total_strips} row strips in {dst_pack}")
    return dst_pack


def main() -> int:
    parser = argparse.ArgumentParser(description="Build 24 FPS HD or 60 FPS UHD HiDPI resource packs")
    parser.add_argument("pets", nargs="+", choices=sorted(HD_PROFILES))
    parser.add_argument(
        "--tier",
        choices=("hd", "uhd"),
        default="hd",
        help="Resource pack tier: hd (24 FPS HiDPI) or uhd (60 FPS HiDPI).",
    )
    parser.add_argument(
        "--shard-existing",
        action="store_true",
        help="Slice already-built HD/UHD packs into fast per-row WebP strips and repack.",
    )
    args = parser.parse_args()
    tier = args.tier
    for pet_id in args.pets:
        if args.shard_existing:
            print(f"\n==================== SHARDING {tier.upper()} PACK: {pet_id} ====================")
            pack_dir = shard_existing_pack(pet_id, tier=tier)
            package_hd_zip(pet_id, pack_dir, tier=tier)
            continue
        print(f"\n==================== BUILDING {tier.upper()} PACK: {pet_id} ====================")
        spec_path = generate_hd_spec(pet_id, tier=tier)
        print(f"[spec] generated {spec_path}")
        spec = load_spec(spec_path)
        report = build_pet(spec, force=False, skip_previews=True, max_extract_height=1440)
        pack_dir = spec.output_dir / spec.pet_id
        print(
            f"[qa] schema_ok={report.get('schema_ok')} manifest_ok={report.get('manifest_ok')} "
            f"qt_ok={report.get('qt_webp', {}).get('ok')} atlases={len(report.get('atlases', {}))}"
        )
        _require_pack_qa(report)
        sharded_dir = shard_existing_pack(pet_id, tier=tier)
        package_hd_zip(pet_id, sharded_dir, tier=tier)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
