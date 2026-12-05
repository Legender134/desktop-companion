from pathlib import Path

from PIL import Image
import pytest
import yaml

from tools import build_hd_packs
from tools.pet_pipeline import cli, video_extract
from tools.pet_pipeline.spec import load_spec


@pytest.fixture
def flight_spec(tmp_path):
    path = tmp_path / "pet_spec.yaml"
    path.write_text(
        """id: songyu
display_name: Flight fixture
burst_footprint_width: 192
actions:
  idle: {label: Idle, role: idle, video: idle.mp4, frame_count: 3, frame_ms: 40}
  takeoffRight: {label: Takeoff, role: interaction, video: takeoff.mp4, frame_count: 4, frame_ms: 33}
  landRight: {label: Land, role: interaction, video: land.mp4, frame_count: 4, frame_ms: 33}
  moveRight:
    label: Flight
    role: move
    direction: right
    video: cruise.mp4
    frame_count: 12
    frame_ms: 84
    takeoff_action: takeoffRight
    land_action: landRight
  flightCruiseRight:
    label: Cruise
    role: move
    direction: right
    copy_from: moveRight
    frame_count: 12
    frame_ms: 84
    loop: false
    repeat_count: 1
  bellMoveRight:
    label: Bell Flight
    role: move
    direction: right
    video: bell.mp4
    frame_count: 10
    frame_ms: 84
  bellFlightCruiseRight:
    label: Bell Cruise
    role: move
    direction: right
    copy_from: bellMoveRight
    frame_count: 10
    frame_ms: 84
    loop: false
    repeat_count: 1
  burstRight:
    label: Burst
    role: burstMove
    direction: right
    video: burst.mp4
    frame_count: 4
    frame_durations: [180, 280, 220, 520]
    travel_start_frame: 1
    travel_end_frame: 3
    rescue_optical_fx: true
    luminous_glow_clean: true
    audio: true
    audio_volume: 0.88
  burstLeft:
    label: Burst left
    role: burstMove
    direction: left
    mirror_of: burstRight
    frame_count: 4
    frame_durations: [180, 280, 220, 520]
    travel_start_frame: 1
    travel_end_frame: 3
    audio: true
    audio_volume: 0.88
""",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    ("cap", "source_height", "expected_filter"),
    [(None, 3840, None), (1440, 3840, "scale=-2:1440:flags=lanczos"), (1440, 1440, None)],
)
def test_build_cli_only_downscales_taller_frames(flight_spec, monkeypatch, cap, source_height, expected_filter):
    work = flight_spec.parent
    (work / "burst.mp4").write_bytes(b"synthetic clip")
    monkeypatch.setattr(video_extract, "probe_video", lambda _path: {"duration": 1.0, "height": source_height})
    filters = []

    def decode(command, *, check):
        filters.append(command[command.index("-vf") + 1] if "-vf" in command else None)
        Image.new("RGB", (24, 32), (160, 160, 160)).save(Path(command[-1] % 1))

    def save_mattes(frames, *_args, rescue_optical_fx, luminous_glow_clean, **_kwargs):
        assert rescue_optical_fx is True
        assert luminous_glow_clean is True
        image = Image.new("RGBA", frames[0].size)
        image.paste((200, 180, 120, 255), (8, 7, 16, 27))
        path = work / "matte.png"
        image.save(path)
        return [path] * len(frames)

    monkeypatch.setattr(video_extract.subprocess, "run", decode)
    monkeypatch.setattr(cli, "matte_frame_paths_cached", save_mattes)
    args = ["build", "--spec", str(flight_spec), "--only-action", "burstRight"]
    if cap is not None:
        args += ["--max-extract-height", str(cap)]

    assert cli.main(args) == 0
    assert filters == [expected_filter]


@pytest.mark.parametrize("cap", ["0", "-1"])
def test_build_cli_rejects_nonpositive_extract_height(flight_spec, cap, capsys):
    with pytest.raises(SystemExit) as error:
        cli.main(["build", "--spec", str(flight_spec), "--max-extract-height", cap])
    assert error.value.code == 2
    assert "--max-extract-height must be positive" in capsys.readouterr().err


def test_load_spec_accepts_optical_rescue_with_luminous_cleanup_and_defaults_to_off(flight_spec):
    actions = {action.name: action for action in load_spec(flight_spec).actions}
    assert actions["burstRight"].rescue_optical_fx is True
    assert actions["burstRight"].luminous_glow_clean is True
    assert actions["burstLeft"].rescue_optical_fx is False


@pytest.mark.parametrize(
    ("action", "overrides", "message"),
    [
        ("burstRight", {"rescue_optical_fx": "false"}, "rescue_optical_fx must be a boolean"),
        ("burstRight", {"rescue_optical_fx": 1}, "rescue_optical_fx must be a boolean"),
        ("idle", {"video": None, "rescue_optical_fx": True}, "requires its own video"),
        ("burstLeft", {"rescue_optical_fx": True}, "requires its own video"),
        ("flightCruiseRight", {"rescue_optical_fx": True}, "requires its own video"),
        ("burstRight", {"rescue_detached_fx": True}, "single rescue method"),
        ("burstRight", {"recover_luminous_trails": True}, "single rescue method"),
        (
            "burstRight", {"overlay_alpha_mode": "additive_black", "luminous_glow_clean": False},
            "cannot combine overlay alpha",
        ),
    ],
)
def test_load_spec_rejects_incompatible_optical_rescue(flight_spec, action, overrides, message):
    data = yaml.safe_load(flight_spec.read_text(encoding="utf-8"))
    data["actions"][action].update(overrides)
    flight_spec.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_spec(flight_spec)


@pytest.mark.parametrize("pet_id", ["songyu", "ziling"])
def test_generate_hd_spec_preserves_flight_and_optical_rescue(flight_spec, monkeypatch, pet_id):
    source = load_spec(flight_spec)
    source_actions = {action.name: action for action in source.actions}
    profile = build_hd_packs.HD_PROFILES[pet_id]
    hd_path = flight_spec.with_name("pet_spec_hd.yaml")
    monkeypatch.setitem(build_hd_packs.HD_PROFILES, pet_id, {
        **profile, "source_spec": flight_spec, "hd_spec_path": hd_path,
    })
    monkeypatch.setattr(build_hd_packs, "probe_video", lambda _path: {"duration": 2.0, "fps": 24.0})

    assert build_hd_packs.generate_hd_spec(pet_id) == hd_path
    hd = load_spec(hd_path)
    assert hd.atlas.pixel_ratio == profile["pixel_ratio"]
    assert hd.burst_footprint_width == source.burst_footprint_width == 192
    actions = {action.name: action for action in hd.actions}
    assert actions["burstRight"] == source_actions["burstRight"]
    assert actions["burstLeft"] == source_actions["burstLeft"]
    assert actions["moveRight"].takeoff_action == "takeoffRight"
    assert actions["moveRight"].land_action == "landRight"
    for name, source_name in (("flightCruiseRight", "moveRight"), ("bellFlightCruiseRight", "bellMoveRight")):
        cruise, video = actions[name], actions[source_name]
        assert cruise.copy_from == source_name
        assert cruise.frame_count == video.frame_count == source_actions[name].frame_count * 2
        assert cruise.frame_ms == video.frame_ms == 42
        assert cruise.loop is False
        assert cruise.repeat_count == 1
