"""FFmpeg-backed video frame extraction with SHA-256 caching."""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image

from .spec import validate_sample_frames


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def probe_video(video_path: Path) -> dict[str, float]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,r_frame_rate,nb_frames,duration:format=duration",
        "-of",
        "json",
        str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    payload = json.loads(res.stdout)
    stream = payload["streams"][0]
    dur_raw = stream.get("duration") or payload.get("format", {}).get("duration")
    fps_num, fps_den = (stream.get("r_frame_rate") or "24/1").split("/")
    fps = float(fps_num) / max(1.0, float(fps_den))
    return {
        "width": float(stream["width"]),
        "height": float(stream["height"]),
        "fps": fps,
        "duration": float(dur_raw) if dur_raw else 0.0,
    }


def extract_video_frames(
    video_path: Path,
    cache_dir: Path,
    action_name: str,
    *,
    frame_count: int,
    trim_start_sec: float = 0.0,
    trim_end_sec: float = 0.0,
    loop_close: bool = True,
    force: bool = False,
    sample_frames: tuple[int, ...] | None = None,
    max_height: int | None = None,
) -> list[Image.Image]:
    if not video_path.is_file():
        raise FileNotFoundError(f"Video not found for action '{action_name}': {video_path}")

    info = probe_video(video_path)
    duration = info["duration"]
    start = max(0.0, trim_start_sec)
    end = max(start + 0.1, duration - max(0.0, trim_end_sec)) if duration > 0 else 0.0

    recipe = {
        "sha256": sha256_file(video_path), "frame_count": frame_count,
        "trim_start_sec": trim_start_sec, "trim_end_sec": trim_end_sec, "loop_close": loop_close,
    }
    if sample_frames is not None:
        recipe["sample_frames"] = validate_sample_frames(sample_frames, frame_count)
    if max_height is not None:
        recipe["max_height"] = int(max_height)
    key_payload = json.dumps(recipe, sort_keys=True)
    cache_key = hashlib.sha256(key_payload.encode("utf-8")).hexdigest()[:16]
    action_cache = cache_dir / "extracted" / f"{action_name}_{cache_key}"
    manifest_path = action_cache / "frames.json"

    if not force and manifest_path.is_file():
        saved = json.loads(manifest_path.read_text(encoding="utf-8"))
        paths = [action_cache / name for name in saved["frames"]]
        if len(paths) == frame_count and all(p.is_file() for p in paths):
            return [Image.open(p).convert("RGB") for p in paths]

    raw_dir = action_cache / "_raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    for old in raw_dir.glob("*.png"):
        old.unlink()

    cmd = ["ffmpeg", "-y", "-v", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(video_path)]
    if end > start:
        cmd += ["-t", f"{end - start:.3f}"]
    if max_height is not None and info.get("height", 0) > max_height:
        cmd += ["-vf", f"scale=-2:{int(max_height)}:flags=lanczos"]
    cmd += ["-vsync", "0", str(raw_dir / "raw_%05d.png")]
    subprocess.run(cmd, check=True)

    raw_paths = sorted(raw_dir.glob("raw_*.png"))
    if not raw_paths:
        raise RuntimeError(f"ffmpeg extracted 0 frames from {video_path}")

    n_raw = len(raw_paths)
    if sample_frames is not None:
        if sample_frames[-1] >= n_raw:
            for raw_path in raw_paths:
                raw_path.unlink()
            raw_dir.rmdir()
            raise ValueError(f"{action_name}: sample frame {sample_frames[-1]} exceeds the {n_raw}-frame trimmed interval")
        chosen = list(sample_frames)
    else:
        # Exclude a duplicate loop endpoint when the clip starts and ends on the same master.
        indices = np.linspace(0, n_raw - 1, frame_count, endpoint=not (loop_close and n_raw > frame_count))
        chosen = [int(round(i)) for i in indices]

    selected_names: list[str] = []
    frames: list[Image.Image] = []
    for out_idx, raw_idx in enumerate(chosen):
        img = Image.open(raw_paths[min(raw_idx, n_raw - 1)]).convert("RGB")
        name = f"frame_{out_idx:03d}.png"
        img.save(action_cache / name, compress_level=1)
        selected_names.append(name)
        frames.append(img)

    for old in raw_dir.glob("*.png"):
        old.unlink()
    raw_dir.rmdir()

    manifest_path.write_text(
        json.dumps({"video": str(video_path), "info": info, "frames": selected_names}, indent=2),
        encoding="utf-8",
    )
    return frames


def _atempo_chain(ratio: float) -> list[str]:
    """Build chained FFmpeg atempo filters (each stage in [0.5, 2.0])."""
    if not math.isfinite(ratio) or ratio <= 0:
        raise ValueError("audio tempo ratio must be positive and finite")
    stages: list[str] = []
    remaining = ratio
    while remaining > 2.0:
        stages.append("atempo=2.0")
        remaining /= 2.0
    while remaining < 0.5:
        stages.append("atempo=0.5")
        remaining /= 0.5
    if abs(remaining - 1.0) > 1e-3:
        stages.append(f"atempo={remaining:.5f}")
    return stages


def extract_synced_audio(
    video_path: Path,
    out_wav_path: Path,
    *,
    target_duration_sec: float,
    trim_start_sec: float = 0.0,
    trim_end_sec: float = 0.0,
) -> bool:
    """Extract audio track from video, pitch-preserving tempo-sync to animation duration, and normalize."""
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=duration:format=duration", "-of", "json",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(probe.stdout)
    streams = payload.get("streams") or []
    if not streams:
        return False
    raw_dur = streams[0].get("duration") or payload.get("format", {}).get("duration")
    src_dur = float(raw_dur) if raw_dur else target_duration_sec
    start = max(0.0, trim_start_sec)
    eff_dur = src_dur - start - max(0.0, trim_end_sec)
    if eff_dur <= 0:
        raise ValueError("audio trims leave no source samples")
    target = float(target_duration_sec)
    if not math.isfinite(target) or target <= 0:
        raise ValueError("target audio duration must be positive and finite")
    ratio = eff_dur / target

    sample_rate = 48_000
    target_samples = round(target * sample_rate)
    filters = [f"atrim=duration={eff_dur:.6f}"]
    filters.extend(_atempo_chain(ratio))
    filters.extend([
        "highpass=f=55",
        "loudnorm=I=-16:TP=-1.5:LRA=11",
        f"aresample={sample_rate}",
        f"atrim=end_sample={target_samples}",
        "afade=t=in:st=0:d=0.04",
        # Tempo processing emits whole filter blocks and may end early. Fade
        # the actual endpoint before adding any samples needed for exact sync.
        "areverse",
        "afade=t=in:st=0:d=0.08",
        "areverse",
        f"apad=whole_len={target_samples}",
    ])
    out_wav_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(video_path)]
    cmd += [
        "-map", "0:a:0", "-af", ",".join(filters),
        "-acodec", "pcm_s16le", "-ar", str(sample_rate), "-ac", "2",
        str(out_wav_path),
    ]
    subprocess.run(cmd, check=True)
    return out_wav_path.is_file() and out_wav_path.stat().st_size > 0
