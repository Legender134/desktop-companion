from pathlib import Path

from PIL import Image
import pytest

from tools.pet_pipeline.align import AlignedAction, StabilizationMetrics
from tools.pet_pipeline.spec import load_spec


def _aligned() -> AlignedAction:
    frame = Image.new("RGBA", (2, 1))
    frame.putdata([(120, 100, 200, 197), (190, 80, 50, 85)])
    preview = frame.resize((4, 2), Image.Resampling.NEAREST)
    return AlignedAction((frame,) * 3, (preview,) * 3, StabilizationMetrics(0, 0, 0, 0), False)


def _load(tmp_path: Path, fields: str):
    spec_path = tmp_path / "pet_spec.yaml"
    spec_path.write_text(
        "id: gradePet\ndisplay_name: Grade pet\nactions:\n"
        "  wave:\n    label: Wave\n    role: interaction\n" + fields,
        encoding="utf-8",
    )
    return load_spec(spec_path).actions[0]


def test_warm_gain_defaults_to_original_frames(tmp_path):
    action = _load(tmp_path, "    video: wave.mp4\n")
    assert action.warm_rgb_gain is None
    assert action.warm_rgb_gain_end is None
    aligned = _aligned()
    assert aligned.with_warm_rgb_gain(action.warm_rgb_gain) is aligned
    assert aligned.with_warm_rgb_gain((1.0, 1.0, 1.0)).frames[0] is aligned.frames[0]


def test_constant_warm_gain_on_both_sizes_preserves_alpha():
    aligned = _aligned()
    warmed = aligned.with_warm_rgb_gain((1.5, 1, 0.8))
    assert warmed.metrics is aligned.metrics
    for frames in (warmed.frames, warmed.highres_frames):
        assert all(frame.getpixel((0, 0)) == (180, 100, 160, 197) for frame in frames)
        assert all(frame.getpixel((frame.width - 1, 0)) == (255, 80, 40, 85) for frame in frames)
    assert aligned.frames[0].getpixel((0, 0)) == (120, 100, 200, 197)
    assert warmed.mirrored().frames[0].getpixel((0, 0)) == (255, 80, 40, 85)


@pytest.mark.parametrize("reverse", (False, True))
def test_warm_gain_bridge_interpolates_to_or_from_identity(tmp_path, reverse):
    gains = ("[1, 1, 1]", "[1.2, 1, 0.8]")
    if reverse:
        gains = gains[::-1]
    action = _load(
        tmp_path,
        f"    video: wave.mp4\n    warm_rgb_gain: {gains[0]}\n    warm_rgb_gain_end: {gains[1]}\n",
    )
    aligned = _aligned()
    warmed = aligned.with_warm_rgb_gain(action.warm_rgb_gain, action.warm_rgb_gain_end)
    expected = [(120, 100, 200, 197), (132, 100, 180, 197), (144, 100, 160, 197)]
    if reverse:
        expected.reverse()
    for frames in (warmed.frames, warmed.highres_frames):
        assert [frame.getpixel((0, 0)) for frame in frames] == expected


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ("    video: wave.mp4\n    warm_rgb_gain: [1, 0]\n", "three finite positive"),
        ("    video: wave.mp4\n    warm_rgb_gain: [1, .nan, 1]\n", "three finite positive"),
        ("    video: wave.mp4\n    warm_rgb_gain: [1, -.inf, 1]\n", "three finite positive"),
        ("    video: wave.mp4\n    warm_rgb_gain: [1, true, 1]\n", "three finite positive"),
        ("    video: wave.mp4\n    warm_rgb_gain: [1, '1', 1]\n", "three finite positive"),
        ("    video: wave.mp4\n    warm_rgb_gain: [1, -1, 1]\n", "three finite positive"),
        ("    video: wave.mp4\n    warm_rgb_gain: [1, 0, 1]\n", "three finite positive"),
        ("    video: wave.mp4\n    warm_rgb_gain_end: [1, 1, 1]\n", "requires warm_rgb_gain"),
        ("    copy_from: idle\n    warm_rgb_gain: [1, 1, 1]\n", "requires a video action"),
        ("    mirror_of: idle\n    warm_rgb_gain: [1, 1, 1]\n", "requires a video action"),
    ],
)
def test_warm_gain_rejects_invalid_specs(tmp_path, fields, message):
    with pytest.raises(ValueError, match=message):
        _load(tmp_path, fields)

