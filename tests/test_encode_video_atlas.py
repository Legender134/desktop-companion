"""Tests for tools/encode_video_atlas.py offline video-atlas encoder & QA gate."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys

import numpy as np
from PIL import Image
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shiyi_desktop_pet._mf_video_decoder import CompactHitmask
from shiyi_desktop_pet._pet_manifest import _parse_atlases
from tools.encode_video_atlas import (
    discover_atlas_jobs,
    encode_atlas_job,
    stack_premul_and_hitmask,
    update_manifest_with_videos,
)


def _make_synthetic_pack(tmp_path: Path, *, frames: int = 8, cw: int = 128, ch: int = 128) -> Path:
    strip_names = []
    cols = 4
    rows = (frames + cols - 1) // cols
    for r in range(rows):
        strip = np.zeros((ch, cw * cols, 4), dtype=np.uint8)
        for c in range(cols):
            idx = r * cols + c
            if idx >= frames:
                break
            x0 = c * cw
            # Draw moving solid + semi-transparent glowing circle
            yy, xx = np.ogrid[:ch, :cw]
            cx = 40 + idx * 6
            cy = 64
            dist = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
            alpha = np.clip((36.0 - dist) * 16.0, 0, 255).astype(np.uint8)
            strip[:, x0 : x0 + cw, 0] = 220
            strip[:, x0 : x0 + cw, 1] = 140
            strip[:, x0 : x0 + cw, 2] = 60
            strip[:, x0 : x0 + cw, 3] = alpha
        name = f"spell_r{r:03d}.webp"
        Image.fromarray(strip, mode="RGBA").save(tmp_path / name, format="WEBP", lossless=True)
        strip_names.append(name)

    manifest = {
        "schemaVersion": 1,
        "petId": "testpet",
        "addonId": "wide-spells",
        "displayName": "Test",
        "atlases": {
            "wideSpell": {
                "path": strip_names[0],
                "cellWidth": cw,
                "cellHeight": ch,
                "rowStrips": strip_names,
            }
        },
        "actions": {
            "castSpell": {
                "label": "Cast",
                "role": "interaction",
                "frameCount": frames,
                "frameDurations": [17, 17, 16] * (frames // 3) + [17] * (frames % 3),
                "layers": [{"atlas": "wideSpell", "row": 0, "startColumn": 0, "anchorX": 64, "anchorY": 128, "hitTest": True}],
            }
        },
    }
    manifest_path = tmp_path / "addon.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest_path


def test_stack_premul_and_hitmask_roundtrip():
    rgba = np.zeros((64, 64, 4), dtype=np.uint8)
    rgba[16:48, 8:24] = [200, 100, 50, 128]
    stacked_bytes, mask_bits, gt_pm = stack_premul_and_hitmask(rgba, scale_div=8)
    assert len(stacked_bytes) == 64 * 128 * 3
    # Premultiplied check: 200 * 128 / 255 ~= 100
    assert abs(int(gt_pm[20, 12, 0]) - 100) <= 1
    assert int(gt_pm[20, 12, 3]) == 128

    raw = CompactHitmask.encode_frames([mask_bits], 8, 8, scale_div=8)
    hm = CompactHitmask.from_bytes(raw)
    assert hm.hit_test(0, 16 / 64, 32 / 64) is True
    assert hm.hit_test(0, 48 / 64, 32 / 64) is False
    # Mirrored flips x from [8, 24) to [40, 56)
    assert hm.hit_test(0, 48 / 64, 32 / 64, mirrored=True) is True


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required for video atlas encode test")
def test_encode_and_manifest_integration(tmp_path):
    manifest_path = _make_synthetic_pack(tmp_path, frames=9, cw=128, ch=128)
    _, jobs = discover_atlas_jobs(manifest_path, min_frames=1)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.atlas_id == "wideSpell"
    assert job.frame_count == 9
    assert job.fps == 60.0

    # Use libx264 8-bit for portable CI-friendly encode test (works even without NVENC)
    res = encode_atlas_job(
        job,
        tmp_path,
        codec="h264",
        bit_depth=8,
        cq=18,
        encoder="svtav1",  # falls through to libx264 for h264
        scale_div=8,
        run_qa=True,
    )
    assert res.video_path.is_file()
    assert res.hitmask_path.is_file()
    assert res.qa.passed
    assert res.qa.white_bg_psnr_db >= 38.0
    assert res.qa.alpha_psnr_db >= 42.0

    update_manifest_with_videos(manifest_path, [res], fps_by_atlas={job.atlas_id: job.fps})
    updated = json.loads(manifest_path.read_text(encoding="utf-8"))
    parsed = _parse_atlases(updated["atlases"], tmp_path)
    assert len(parsed) == 1
    assert parsed[0].video is not None
    assert parsed[0].video.codec == "h264"
    assert parsed[0].video.frame_count == 9
    assert parsed[0].video.hitmask_path == res.hitmask_path


def test_discover_atlas_jobs_covers_multi_action_packed_atlas(tmp_path):
    manifest_path = _make_synthetic_pack(tmp_path, frames=12, cw=128, ch=128)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    # Pack two actions into the same atlas (row 0 = 4 frames, row 1 = 8 frames => 12 cells total)
    data["actions"]["castSpell"]["frameCount"] = 4
    data["actions"]["castSpell"]["frameDurations"] = [17, 17, 16, 17]
    data["actions"]["secondSpell"] = {
        "label": "Second",
        "role": "interaction",
        "frameCount": 8,
        "frameDurations": [17, 17, 16] * 2 + [17, 17],
        "layers": [{"atlas": "wideSpell", "row": 1, "startColumn": 0, "anchorX": 64, "anchorY": 128, "hitTest": True}],
    }
    manifest_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    _, jobs = discover_atlas_jobs(manifest_path, min_frames=1)
    assert len(jobs) == 1
    assert jobs[0].atlas_id == "wideSpell"
    assert jobs[0].frame_count == 12
