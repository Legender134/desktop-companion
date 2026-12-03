from dataclasses import replace
import json

import numpy as np
from PIL import Image
import pytest

from tools.pet_pipeline import align, cli
from tools.pet_pipeline.align import (
    AxisMotion,
    FrameAligner,
    _stabilize_body_motion,
    measure_body_motion,
)
from tools.pet_pipeline.spec import AlignConfig, load_spec


def _flight_frame(dx=0, dy=0, *, flutter=0):
    frame = Image.new("RGBA", (96, 128))

    def draw(color, bounds):
        left, top, right, bottom = bounds
        frame.paste(color, (left + dx, top + dy, right + dx, bottom + dy))

    draw((180, 165, 140, 255), (57, 25, 70, 46))
    draw((60, 40, 30, 255), (56, 25, 61, 39))
    draw((45, 55, 90, 255), (65, 33, 68, 36))
    draw((35, 60, 170, 255), (53, 44, 69, 59))
    draw((200, 185, 85, 255), (55, 48, 59, 55))
    draw((140, 135, 250, 255), (40, 59, 64, 73))
    draw((85, 50, 180, 255), (32 - flutter, 64, 45, 72 + flutter))
    return frame


def test_upper_body_registration_is_opt_in_and_preserves_independent_flutter():
    frames = [_flight_frame(), _flight_frame(4, 4, flutter=3), _flight_frame(-2, 1, flutter=1)]
    aligner = FrameAligner(
        frames[0], (96, 128), (192, 256), AlignConfig(mode="fixed_camera"),
        envelope_frames=frames,
    )
    original = aligner.align_action(frames, allow_vertical_motion=True)
    explicit_off = aligner.align_action(frames, allow_vertical_motion=True, stabilize_body_motion=False)
    stabilized = aligner.align_action(frames, allow_vertical_motion=True, stabilize_body_motion=True)

    assert [frame.tobytes() for frame in original.frames] == [
        frame.tobytes() for frame in explicit_off.frames
    ]
    assert original.frames[0].tobytes() == stabilized.frames[0].tobytes()
    assert stabilized.metrics.edge_clipped_frames == original.metrics.edge_clipped_frames == 0
    for before, after in zip(original.frames, stabilized.frames, strict=True):
        assert before.getchannel("A").histogram() == after.getchannel("A").histogram()
    measured_before = measure_body_motion(original.frames, loop=True)
    measured_after = measure_body_motion(stabilized.frames, loop=True)
    assert measured_before.matched_frames == measured_after.matched_frames == len(frames)
    assert measured_before.upper_body_x.span_px >= 4
    assert measured_before.upper_body_y.span_px >= 3
    assert measured_after.upper_body_x.span_px == measured_after.upper_body_y.span_px == 0
    assert measured_after.lower_body_x.span_px > 0
    assert measured_after.lower_body_y.span_px > 0
    preview_motion = measure_body_motion(stabilized.highres_frames, loop=True)
    assert preview_motion.upper_body_x.span_px <= 2
    assert preview_motion.upper_body_y.span_px <= 2


def test_body_stabilization_respects_soft_alpha_edges_in_both_sizes():
    first = _flight_frame()
    second = _flight_frame(6, 3)
    second.putpixel((4, 90), (11, 22, 33, 2))
    frames = [first, second]
    previews = [frame.resize((192, 256), Image.Resampling.NEAREST) for frame in frames]
    previews[1].putpixel((3, 170), (55, 66, 77, 1))
    before = frames[1], previews[1]

    _stabilize_body_motion(frames, previews)

    assert frames[1].getpixel((3, 87)) == (11, 22, 33, 2)
    assert previews[1].getpixel((1, 164)) == (55, 66, 77, 1)
    for original, shifted in zip(before, (frames[1], previews[1]), strict=True):
        original_pixels, shifted_pixels = np.asarray(original), np.asarray(shifted)
        assert np.array_equal(
            original_pixels[original_pixels[:, :, 3] > 0], shifted_pixels[shifted_pixels[:, :, 3] > 0],
        )
    measured = measure_body_motion(tuple(frames), loop=True)
    assert measured.upper_body_x.span_px == 5
    assert measured.upper_body_y.span_px == 0


def test_flight_motion_uses_real_foreground_and_includes_loop_seam():
    frames = tuple(_flight_frame(i * 2, -i * 2) for i in range(3))
    assert all(frame.getchannel("A").crop((0, 99, 96, 124)).getbbox() is None for frame in frames)

    measured = measure_body_motion(frames, loop=True)

    assert measured.upper_body_method == "upper_body_template"
    assert measured.visible_frames == measured.matched_frames == 3
    for motion in (measured.upper_body_x, measured.upper_body_y, measured.lower_body_x, measured.lower_body_y):
        assert motion == AxisMotion(4, 2, 4)
    assert measure_body_motion(frames, loop=False).upper_body_y.loop_seam_px is None


def test_lost_upper_body_track_reports_silhouette_motion_with_missing_frames():
    first = Image.new("RGBA", (32, 48))
    first.paste((128, 128, 128, 255), (21, 10, 28, 33))
    last = Image.new("RGBA", first.size)
    last.paste(first, (-3, 4))
    frames = (first, Image.new("RGBA", first.size), last)

    measured = measure_body_motion(frames, loop=True)

    assert measured.upper_body_method == "opaque_silhouette"
    assert measured.visible_frames == 2
    assert measured.matched_frames == 0
    assert measured.upper_body_x == AxisMotion(3, None, 3)
    assert measured.upper_body_y == AxisMotion(4, None, 4)


def test_declared_effect_only_frame_is_excluded_from_body_track_and_seam():
    fx = Image.new("RGBA", (96, 128), (224, 123, 235, 255))
    frames = (fx, _flight_frame(), fx, _flight_frame(3, 2))
    measured = measure_body_motion(frames, loop=True, effect_only=frozenset({0, 2}))
    assert measured.visible_frames == measured.matched_frames == 2
    assert measured.upper_body_method == "upper_body_template"
    assert measured.upper_body_x == AxisMotion(3, None, None)
    assert measured.lower_body_y == AxisMotion(2, None, None)


_SPEC = """id: flightPet
display_name: Flight pet
burst_footprint_width: 48
atlas:
  cell_width: 96
  cell_height: 128
  columns_per_row: 3
  highres_preview_size: [192, 256]
  webp_lossless: true
align: {mode: fixed_camera}
actions:
  idle: {label: Idle, role: idle, video: idle.mp4, frame_count: 1}
  glide:
    label: Right
    role: move
    direction: right
    video: glide.mp4
    frame_count: 3
    allow_vertical_motion: true
    stabilize_body_motion: true
  glideLeft: {label: Left, role: move, direction: left, mirror_of: glide}
  lift:
    label: Takeoff
    role: interaction
    video: lift.mp4
    frame_count: 3
    allow_vertical_motion: true
"""


def test_build_measures_flight_and_mirror_and_exempts_intended_ascent(tmp_path, monkeypatch):
    spec_file = tmp_path / "pet_spec.yaml"
    spec_file.write_text(_SPEC, encoding="utf-8")
    spec = load_spec(spec_file)
    assert [action.stabilize_body_motion for action in spec.actions] == [False, True, False, False]

    def extract(_video, _cache_dir, name, *, frame_count, **_opts):
        return [_flight_frame(i * 2, -i * 2, flutter=i) for i in range(frame_count)]

    def save_mattes(frames, _config, cache_dir, name, **_opts):
        cache_dir.mkdir(parents=True, exist_ok=True)
        paths = [cache_dir / f"{name}{index}.png" for index in range(len(frames))]
        for path, frame in zip(paths, frames, strict=True):
            frame.save(path)
        return paths

    monkeypatch.setattr(cli, "extract_video_frames", extract)
    monkeypatch.setattr(cli, "matte_frame_paths_cached", save_mattes)
    report = cli.build_pet(spec)
    assert report["all_gates_pass"], report
    manifest = json.loads((spec.output_dir / spec.pet_id / "pet.json").read_text(encoding="utf8"))
    assert manifest["burstFootprintWidth"] == 48
    assert "body_motion" not in report["actions"]["idle"]
    glide = report["actions"]["glide"]
    left = report["actions"]["glideLeft"]
    ascent = report["actions"]["lift"]
    assert glide["stabilization_ok"] and left["stabilization_ok"]
    assert glide["body_motion"] == left["body_motion"]
    assert glide["body_motion"]["upper_body_y"]["span_px"] == 0
    assert glide["body_motion"]["lower_body_y"]["span_px"] > 0
    assert ascent["pass"] and "stabilization_ok" not in ascent
    assert ascent["body_motion"]["upper_body_y"]["span_px"] >= 3
    assert ascent["body_motion"]["upper_body_y"]["loop_seam_px"] is None
    assert ascent["metrics"]["max_footline_drift_px"] > 0

    monkeypatch.setattr(align, "_stabilize_body_motion", lambda *_frames: None)
    bad_spec = replace(spec, output_dir=tmp_path / "bad")
    rejected = cli.build_pet(bad_spec)
    assert not rejected["all_gates_pass"]
    assert not rejected["actions"]["glide"]["stabilization_ok"]
    assert not rejected["actions"]["glideLeft"]["stabilization_ok"]
    assert rejected["actions"]["glide"]["clip_ok"]
    assert rejected["actions"]["glide"]["body_motion"]["matched_frames"] == 3

    # A MOVE without the vertical-motion flag still measures the visible body.
    ground = replace(
        spec, output_dir=tmp_path / "ground",
        actions=tuple(replace(a, allow_vertical_motion=False, stabilize_body_motion=False)
                      if a.role == "move" else a for a in spec.actions),
    )
    moving = cli.build_pet(ground)["actions"]["glide"]
    assert moving["body_motion"]["upper_body_x"]["span_px"] >= 3
    assert moving["metrics"]["max_anchor_x_drift_px"] == moving["body_motion"]["upper_body_x"]["span_px"]
    assert not moving["anchor_x_ok"]


def test_stabilization_config_requires_a_boolean_and_direct_body_frames(tmp_path):
    spec_file = tmp_path / "pet_spec.yaml"
    spec_file.write_text(
        _SPEC.replace("stabilize_body_motion: true", "stabilize_body_motion: 'true'"), encoding="utf-8",
    )
    with pytest.raises(ValueError, match="stabilize_body_motion must be a boolean"):
        load_spec(spec_file)
    spec_file.write_text(
        _SPEC.replace("mirror_of: glide}", "mirror_of: glide, stabilize_body_motion: true}"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="stabilize_body_motion requires its own body video"):
        load_spec(spec_file)
