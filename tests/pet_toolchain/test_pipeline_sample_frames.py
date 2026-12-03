from hashlib import sha256
import json
from pathlib import Path

from PIL import Image
import pytest

from tools.pet_pipeline import video_extract
from tools.pet_pipeline.spec import ActionSpec


def test_selected_samples_keep_native_pixels_and_separate_legacy_cache(tmp_path, monkeypatch):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"test footage")
    monkeypatch.setattr(video_extract, "probe_video", lambda path: {"duration": 1.0})
    calls = []

    def decode(command, check):
        calls.append(command)
        for i in range(7):
            path = Path(command[-1] % (i + 1))
            Image.new("RGB", (8, 16), (i * 25, 15, 85)).save(path)

    monkeypatch.setattr(video_extract.subprocess, "run", decode)
    opts = dict(frame_count=3, loop_close=False)
    sample = video_extract.extract_video_frames
    automatic = sample(video, tmp_path, "flight", **opts)
    old_recipe = dict(sha256=video_extract.sha256_file(video), frame_count=3, loop_close=False,
                      trim_start_sec=0.0, trim_end_sec=0.0)
    old_key = sha256(json.dumps(old_recipe, sort_keys=True).encode()).hexdigest()[:16]
    assert (tmp_path / "extracted" / f"flight_{old_key}" / "frames.json").is_file()
    assert [img.getpixel((0, 0))[0] for img in automatic] == [0, 75, 150]
    for _ in range(2):
        picked = sample(video, tmp_path, "flight", sample_frames=(0, 2, 5), **opts)
        assert [img.getpixel((0, 0))[0] for img in picked] == [0, 50, 125]
    assert len(calls) == 2
    with pytest.raises(ValueError, match="trimmed interval"):
        sample(video, tmp_path, "flight", sample_frames=(0, 2, 7), **opts)
    assert not list((tmp_path / "extracted").rglob("_raw"))


@pytest.mark.parametrize("indices", [(0, 2), (0, 1, 1), (0, 4, 2), (True, 2, 4), (-1, 0, 1)])
def test_invalid_sample_frames_are_rejected(indices):
    with pytest.raises(ValueError, match="sample_frames"):
        ActionSpec("fly", "Fly", "move", video=Path("flight.mp4"), frame_count=3, sample_frames=indices)


def test_mirrors_cannot_select_video_samples():
    with pytest.raises(ValueError, match="own frames"):
        ActionSpec("left", "Left", "move", mirror_of="right", frame_count=2, sample_frames=(0, 1))
