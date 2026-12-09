from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import wave

from PIL import Image
import pytest

from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.pet_registry import PetRegistry

from tools.pet_pipeline import cli, matting, pack_and_qa
from tools.pet_pipeline.align import AlignedAction, StabilizationMetrics, align_overlay_action
from tools.pet_pipeline.spec import ActionSpec, MattingConfig, load_spec


_SPEC = """id: overlayPet
display_name: Overlay pet
atlas:
  cell_width: 24
  cell_height: 32
  columns_per_row: 3
  max_rows_per_atlas: 1
  highres_preview_size: [48, 64]
  webp_lossless: true
align: {top_margin_px: 3, bottom_margin_px: 3, side_margin_px: 3}
form_transition_effect: {action: formShiftOverlay, swap_frame: 1}
form_rotation: {mode: peerUniform}
actions:
  formShiftOverlay:
    label: Shared transition
    role: interaction
    video: effect.mp4
    overlay_alpha_mode: additive_black
    frame_count: 3
    frame_durations: [50, 70, 90]
    loop: false
    loop_close: false
    show_in_menu: false
    include_in_showcase: false
    audio: true
  sparks: {label: Sparks, role: interaction, video: sparks.mp4, overlay_alpha_mode: additive_black, frame_count: 1}
  greet: {label: Greet, role: interaction, video: greet.mp4, frame_count: 1}
  idle: {label: Idle, role: idle, video: idle.mp4, frame_count: 1}
  moveRight: {label: Right, role: move, direction: right, copy_from: idle}
  moveLeft: {label: Left, role: move, direction: left, mirror_of: moveRight}
  dash: {label: Dash, role: burstMove, direction: right, video: dash.mp4, frame_count: 3}
forms:
  default:
    label: Default
    idleAction: idle
    moveRightAction: moveRight
    moveLeftAction: moveLeft
    burstRightAction: dash
    representativeAction: idle
    interactionActions: [greet]
    minDurationMs: 1000
    maxDurationMs: 2000
"""


def _load(tmp_path: Path, text: str = _SPEC):
    spec_path = tmp_path / "pet_spec.yaml"
    spec_path.write_text(text, encoding="utf-8")
    return load_spec(spec_path)


def _body() -> Image.Image:
    frame = Image.new("RGBA", (24, 32))
    frame.paste((110, 80, 200, 255), (7, 6, 17, 26))
    return frame


def _plates() -> list[Image.Image]:
    blank = Image.new("RGB", (24, 32))
    flare = blank.copy()
    flare.paste((45, 18, 90), (2, 4, 6, 8))
    return [blank, flare, blank]


def test_additive_black_round_trips_colored_glow_and_soft_edges() -> None:
    frame = Image.new("RGB", (4, 1))
    pixels = [(0, 0, 0), (2, 0, 1), (47, 138, 92), (255, 85, 23)]
    frame.putdata(pixels)
    overlay = matting.extract_additive_black(frame)
    assert overlay.mode == "RGBA"
    assert [overlay.getpixel((x, 0))[3] for x in range(frame.width)] == [0, 2, 138, 255]
    assert overlay.getpixel((0, 0)) == (0, 0, 0, 0)
    assert overlay.getpixel((1, 0)) == (255, 0, 128, 2)
    rendered = Image.alpha_composite(Image.new("RGBA", frame.size, (0, 0, 0, 255)), overlay)
    assert [rendered.getpixel((x, 0))[:3] for x in range(frame.width)] == pixels


def test_overlay_matte_cache_is_separate_and_reused(tmp_path, monkeypatch) -> None:
    plates = _plates()
    calls = []

    def fake_body_matte(frame, config, *, bg_rgb):
        calls.append(frame)
        return _body()

    config = MattingConfig()
    monkeypatch.setattr(matting, "matte_frame", fake_body_matte)
    body_paths = matting.matte_frame_paths_cached(plates, config, tmp_path, "same-source")
    overlay_paths = matting.matte_frame_paths_cached(
        plates, config, tmp_path, "same-source", overlay_alpha_mode="additive_black"
    )
    assert len(calls) == len(plates)
    assert body_paths[0].parent != overlay_paths[0].parent
    with Image.open(overlay_paths[0]) as blank, Image.open(overlay_paths[1]) as effect:
        assert blank.getchannel("A").getbbox() is None
        assert effect.getpixel((3, 5)) == (128, 51, 255, 90)

    def unexpected_rebuild(frame):
        pytest.fail("cached overlay was extracted again")

    monkeypatch.setattr(matting, "extract_additive_black", unexpected_rebuild)
    assert matting.matte_frame_paths_cached(
        plates, config, tmp_path, "same-source", overlay_alpha_mode="additive_black"
    ) == overlay_paths


def test_overlay_alignment_keeps_plate_positions_and_detects_clipped_source() -> None:
    blank = Image.new("RGBA", (12, 20))
    edge = blank.copy()
    edge.paste((255, 0, 0, 96), (0, 5, 2, 8))
    action = align_overlay_action([blank, edge, blank], (24, 20), (48, 40))
    assert action.frames[0].getchannel("A").getbbox() is None
    assert action.frames[2].getchannel("A").getbbox() is None
    assert action.frames[1].getpixel((6, 5)) == (255, 0, 0, 96)
    assert action.frames[1].getpixel((5, 5))[3] == 0
    assert action.highres_frames[1].getpixel((13, 12))[3] > 24
    assert action.metrics.edge_clipped_frames == 1


@pytest.mark.parametrize(("old", "new", "error"), [
    ("additive_black", "screen", "overlay_alpha_mode"),
    ("mode: peerUniform", "mode: shuffle", "form_rotation.mode"),
    ("swap_frame: 1", "swap_frame: true", "form_transition_effect.swap_frame"),
    ("action: formShiftOverlay", "action: missing", "form_transition_effect.action references an unknown action"),
    ("swap_frame: 1", "swapFrame: 1", "must contain action and swap_frame"),
])
def test_overlay_authoring_rejects_invalid_fields(tmp_path, old, new, error) -> None:
    with pytest.raises(ValueError, match=error):
        _load(tmp_path, _SPEC.replace(old, new, 1))


def test_build_cli_packs_overlay_and_form_metadata(tmp_path, monkeypatch) -> None:
    spec = _load(tmp_path)
    plate_frames = _plates()
    matte_calls = []

    def extract(video, cache_dir, name, *, frame_count, loop_close, **options):
        if name == "formShiftOverlay":
            assert not loop_close
            return plate_frames
        if name == "sparks":
            return [plate_frames[1]]
        return [_body().convert("RGB")] * frame_count

    def body_matte(frame, config, *, bg_rgb):
        matte_calls.append(frame)
        return _body()

    def write_audio(video, path, *, target_duration_sec, **options):
        assert video.name == "effect.mp4"
        assert target_duration_sec == pytest.approx(0.21)
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\0\0" * 1680)
        return True

    monkeypatch.setattr(cli, "extract_video_frames", extract)
    monkeypatch.setattr(matting, "matte_frame", body_matte)
    monkeypatch.setattr(pack_and_qa, "extract_synced_audio", write_audio)

    assert cli.build_pet(spec, only_action="formShiftOverlay")["metrics"].edge_clipped_frames == 0
    assert matte_calls == []
    report = cli.build_pet(spec)
    assert report["all_gates_pass"], report
    assert len(matte_calls) == 5
    assert report["actions"]["sparks"]["overlay_visible"]
    assert report["actions"]["formShiftOverlay"]["overlay_visible"]

    pack_dir = Path(report["pack_dir"])
    manifest = json.loads((pack_dir / "pet.json").read_text(encoding="utf-8"))
    assert manifest["formTransitionEffect"] == {"action": "formShiftOverlay", "swapFrame": 1}
    assert manifest["formRotation"] == {"mode": "peerUniform"}
    assert manifest["forms"]["default"]["burstRightAction"] == "dash"
    assert manifest["forms"]["default"]["minDurationMs"] == 1000
    assert manifest["forms"]["default"]["maxDurationMs"] == 2000
    assert manifest["iconFrame"] == {"atlas": "main4", "row": 0, "column": 0}
    effect = manifest["actions"]["formShiftOverlay"]
    assert effect["frameDurations"] == [50, 70, 90]
    assert effect["audio"] == "audio_formShiftOverlay.wav"
    with Image.open(pack_dir / "spritesheet.webp") as sheet:
        assert sheet.getpixel((3, 5))[3] == 0
        assert sheet.getpixel((27, 5)) == (128, 51, 255, 90)
        assert sheet.getpixel((51, 5))[3] == 0

    definition = PetRegistry._load_definition(pack_dir, is_bundled=False)
    catalog = AnimationCatalog.load_definition(definition)
    catalog.validate_atlases()
    assert catalog.movement_actions_for("default", 1)[-1].key == "dash"


def _aligned_for_pack(overlay):
    body = _body()
    metrics = StabilizationMetrics(0, 0, 0, 0)
    idle = AlignedAction((body,), (), metrics, False)
    return {
        "formShiftOverlay": overlay,
        "sparks": AlignedAction((overlay.frames[1],), (), metrics, True),
        "idle": idle,
        "moveRight": idle,
        "moveLeft": idle.mirrored(),
        "greet": idle,
        "dash": AlignedAction((body,) * 3, (), metrics, False),
    }


def _without_video(spec):
    return replace(
        spec,
        actions=tuple(replace(action, video=None) for action in spec.actions),
    )


def test_mirrored_burst_reuses_only_an_explicitly_requested_synced_wav(tmp_path, monkeypatch):
    spec = _load(tmp_path)
    source = next(action for action in spec.actions if action.name == "dash")
    source = replace(source, audio=True, audio_volume=0.85)
    left = replace(source, name="dashLeft", video=None, direction="left", mirror_of="dash")
    spec = replace(spec, actions=tuple(
        source if action.name == "dash" else replace(action, video=None, audio=False) for action in spec.actions
    ) + (left,))
    aligned = _aligned_for_pack(align_overlay_action(map(matting.extract_additive_black, _plates()), (24, 32), (24, 32)))
    aligned["dash"] = replace(aligned["dash"], highres_frames=tuple(
        frame.resize((48, 64)) for frame in aligned["dash"].frames
    ))
    aligned["dashLeft"] = aligned["dash"].mirrored()

    def audio(video, path, *, target_duration_sec, **kwargs):
        assert video == source.video
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            wav.writeframes(bytes(round(target_duration_sec * 8000) * 2))
        return True

    monkeypatch.setattr(pack_and_qa, "extract_synced_audio", audio)
    assert pack_and_qa.pack_and_verify(spec, aligned)["all_gates_pass"]
    pack = spec.output_dir / spec.pet_id
    manifest = json.loads((pack / "pet.json").read_text(encoding="utf8"))
    assert manifest["actions"]["dashLeft"]["audio"] == manifest["actions"]["dash"]["audio"]
    assert [p.name for p in pack.glob("*.wav")] == ["audio_dash.wav"]
    assert "audio" not in manifest["actions"]["moveLeft"]
    with pytest.raises(ValueError, match="source frame timings"):
        pack_and_qa.pack_and_verify(replace(spec, actions=spec.actions[:-1] + (replace(left, frame_ms=150),)), aligned)


@pytest.mark.parametrize(("field", "value", "error"), [
    ("burstRightAction", "missing", "unknown action"),
    ("burstRightAction", "greet", "burstRightAction"),
    ("minDurationMs", 2001, "minDurationMs"),
])
def test_pipeline_qa_checks_runtime_form_references_in_saved_pack(tmp_path, field, value, error):
    spec = _without_video(_load(tmp_path))
    spec.forms["default"][field] = value
    overlay = align_overlay_action(map(matting.extract_additive_black, _plates()), (24, 32), (24, 32))
    report = pack_and_qa.pack_and_verify(spec, _aligned_for_pack(overlay))
    assert report["schema_ok"], report
    assert not report["all_gates_pass"]
    assert any(error in message for message in report["manifest_errors"]), report


def test_pipeline_qa_checks_actual_overlay_frame_count_and_visibility(tmp_path) -> None:
    spec = _without_video(_load(tmp_path, _SPEC.replace("swap_frame: 1", "swap_frame: 3")))
    blank = Image.new("RGBA", (24, 32))
    overlay = align_overlay_action([blank] * 3, (24, 32), (24, 32))
    report = pack_and_qa.pack_and_verify(spec, _aligned_for_pack(overlay))
    assert report["schema_ok"], report
    assert not report["all_gates_pass"]
    assert any("swapFrame" in message for message in report["manifest_errors"]), report
    assert not report["actions"]["formShiftOverlay"]["overlay_visible"]


def test_qa_rejects_empty_body_cells_outside_the_shared_overlay(tmp_path) -> None:
    spec = _without_video(_load(tmp_path))
    overlay = align_overlay_action(map(matting.extract_additive_black, _plates()), (24, 32), (24, 32))
    aligned = _aligned_for_pack(overlay)
    aligned["sparks"] = replace(aligned["sparks"], frames=(overlay.frames[0],))
    report = pack_and_qa.pack_and_verify(spec, aligned)
    assert report["schema_ok"] and not report["manifest_errors"], report
    assert not report["all_gates_pass"]
    assert report["atlases"]["main2"]["pillow_error"] == "atlas main2 body cell at row 0 column 0 is empty"


@pytest.mark.parametrize("use", ("interaction", "shortcut"))
def test_qa_and_runtime_require_visible_cells_when_shared_overlay_is_also_playable(tmp_path, use):
    spec = _without_video(_load(tmp_path))
    if use == "interaction":
        spec.forms["default"]["interactionActions"].append("formShiftOverlay")
    else:
        spec = replace(spec, digit_shortcuts={"1": "formShiftOverlay"})
    overlay = align_overlay_action(map(matting.extract_additive_black, _plates()), (24, 32), (24, 32))
    report = pack_and_qa.pack_and_verify(spec, _aligned_for_pack(overlay))

    assert report["schema_ok"] and report["manifest_ok"]
    assert report["qt_webp"]["ok"]
    assert not report["all_gates_pass"]
    assert report["atlases"]["main"]["pillow_error"] == "atlas main body cell at row 0 column 0 is empty"
    definition = PetRegistry._load_definition(Path(report["pack_dir"]), is_bundled=False)
    catalog = AnimationCatalog.load_definition(definition)
    with pytest.raises(ValueError, match="atlas main body cell at row 0 column [02] is empty"):
        catalog.validate_atlases()


def test_generated_forms_exclude_overlay_interaction(tmp_path) -> None:
    spec = replace(_without_video(_load(tmp_path)), forms=None)
    overlay = align_overlay_action(map(matting.extract_additive_black, _plates()), (24, 32), (24, 32))
    report = pack_and_qa.pack_and_verify(spec, _aligned_for_pack(overlay))
    assert report["all_gates_pass"], report
    pack_dir = Path(report["pack_dir"])
    manifest = json.loads((pack_dir / "pet.json").read_text(encoding="utf-8"))
    assert manifest["forms"]["default"]["interactionActions"] == ["greet"]


def test_pipeline_uses_expanded_atlas_count(tmp_path) -> None:
    spec = replace(
        _without_video(_load(tmp_path)),
        forms=None,
        form_transition_effect=None,
        form_rotation=None,
        actions=(
            ActionSpec("idle", "Idle", "idle"),
            ActionSpec("moveRight", "Right", "move", direction="right"),
            ActionSpec("moveLeft", "Left", "move", direction="left"),
            *(ActionSpec(f"gesture{i}", f"Gesture {i}", "interaction") for i in range(125)),
        ),
    )
    frame = _body()
    aligned = AlignedAction((frame,), (), StabilizationMetrics(0, 0, 0, 0), False)
    report = pack_and_qa.pack_and_verify(spec, {action.name: aligned for action in spec.actions})
    assert report["all_gates_pass"], report
    assert len(report["atlases"]) == 128

    overflow_spec = replace(
        spec,
        actions=(*spec.actions, *(ActionSpec(f"extra{i}", f"Extra {i}", "interaction") for i in range(385))),
        output_dir=tmp_path / "overflow",
    )
    with pytest.raises(ValueError, match="more than 512 atlases"):
        pack_and_qa.pack_and_verify(
            overflow_spec, {action.name: aligned for action in overflow_spec.actions}
        )
    assert not overflow_spec.output_dir.exists()
