"""Voice sidecar, independent playback, and presentation contracts."""

from dataclasses import FrozenInstanceError, replace
import json
import os
from pathlib import Path
from random import Random
import subprocess
import sys
import wave

import pytest
from jsonschema import Draft202012Validator, ValidationError
from PySide6.QtCore import QElapsedTimer, QPoint, QRect, QTimer, QUrl, Qt
from PySide6.QtMultimedia import QMediaDevices, QMediaPlayer, QSoundEffect
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QApplication, QSlider, QWidget

from app_support import _StaticPetRegistry, _controller
from pack_support import dynamic_manifest, write_fixture_atlases, write_manifest
from shiyi_desktop_pet import voice_player as voice_module
from shiyi_desktop_pet.audio_player import ActionAudioPlayer
from shiyi_desktop_pet.menu_controller import MenuCommand, MenuController
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings, SettingsStore
from shiyi_desktop_pet.speech_bubble import SpeechBubbleWindow
from shiyi_desktop_pet.ui.state import capabilities
from shiyi_desktop_pet.voice_controller import VoiceController
from shiyi_desktop_pet.voice_pack import VoiceClipDefinition, VoiceClipSelector, VoicePackDefinition, load_voice_pack
from shiyi_desktop_pet.voice_player import VoicePlayer


def _write_wav(path):
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\0\0" * 1280)


def _clip(clip_id="first", **fields):
    return {
        "id": clip_id,
        "file": f"voice_{clip_id}.wav",
        "text": f"来和你说句话 {clip_id}",
        "category": "greeting",
        "durationMs": 160,
        **fields,
    }


def _write_voice(directory, clips, **fields):
    document = {"schemaVersion": 1, "clips": clips, **fields}
    (directory / "voice.json").write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return document


@pytest.fixture
def voice_assets(tmp_path):
    manifest = dynamic_manifest("voiceFixture")
    for action in ("talkGentle", "talkPlayful", "talkAlert", "talkCustom"):
        manifest["actions"][action] = manifest["actions"]["hello"] | {"label": action}
    directory = write_manifest(tmp_path, manifest)
    write_fixture_atlases(directory, manifest)
    pet = PetRegistry._load_definition(directory, is_bundled=False)
    for clip in ("first", "second", "third", "fourth", "firstCopy", "firstcopy"):
        _write_wav(directory / f"voice_{clip}.wav")
    return directory, pet


def test_optional_sidecar_and_valid_schema(voice_assets, repo_root):
    directory, pet = voice_assets
    assert load_voice_pack(directory, pet) is None
    assert not pet.has_voice
    document = _write_voice(
        directory,
        [_clip(speechStartMs=15, speechEndMs=130, volume=0.75, actions=["hello"], forms=["default"])],
        defaults={"cooldownMs": 600, "volume": 0.5},
    )
    schema = json.loads((repo_root / "schemas/voice-pack.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    validator.validate(document)
    with pytest.raises(ValidationError):
        validator.validate(document | {"clips": [_clip(file="../voice_first.wav")]})
    voice = load_voice_pack(directory, pet)
    clip, = voice.clips
    assert (clip.duration_ms, clip.speech_start_ms, clip.speech_end_ms, clip.volume) == (160, 15, 130, 0.75)
    assert clip.file == directory / "voice_first.wav"
    assert (voice.cooldown_ms, voice.volume) == (600, 0.5)
    assert voice.files == (directory / "voice.json", clip.file)
    with pytest.raises(FrozenInstanceError):
        clip.volume = 0.1


@pytest.mark.parametrize("schema_version", [0, 2, True, "1", None])
def test_unsupported_voice_schema_version_is_rejected(voice_assets, schema_version):
    directory, pet = voice_assets
    _write_voice(directory, [_clip()], schemaVersion=schema_version)
    with pytest.raises(ValueError, match="schemaVersion"):
        load_voice_pack(directory, pet)


@pytest.mark.parametrize(("fields", "message"), [
    ({"id": "../first"}, "safe id"),
    ({"file": "../voice_first.wav"}, "bare name"),
    ({"file": r"..\voice_first.wav"}, "bare name"),
    ({"file": r"C:\voice_first.wav"}, "bare name"),
    ({"file": "voice_first.wav:stream"}, "bare name"),
    ({"file": "voice_second.wav"}, "bare name"),
    ({"text": "  "}, "text"),
    ({"durationMs": 0}, "durationMs"),
    ({"speechEndMs": 161}, "speechEndMs"),
    ({"speechStartMs": 50, "speechEndMs": 50}, "speechStartMs"),
    ({"forms": ["missing"]}, "forms"),
    ({"actions": ["missing"]}, "actions"),
    ({"triggers": ["hello", "hello"]}, "triggers"),
    ({"speakingAction": "rest"}, "finite interaction"),
    ({"speakingAction": "missing"}, "finite interaction"),
    ({"volume": 1.1}, "volume"),
    ({"weight": False}, "weight"),
])
def test_invalid_voice_clip_fields_are_rejected(voice_assets, fields, message):
    directory, pet = voice_assets
    _write_voice(directory, [_clip() | fields])
    with pytest.raises(ValueError, match=message):
        load_voice_pack(directory, pet)


def test_voice_ids_are_case_insensitively_unique(voice_assets):
    directory, pet = voice_assets
    _write_voice(directory, [_clip("firstCopy"), _clip("firstcopy")])
    with pytest.raises(ValueError, match="distinct ids"):
        load_voice_pack(directory, pet)


@pytest.mark.parametrize(("contents", "message"), [
    (b"", "8 MiB"),
    (b"RIFF\x04\0\0\0DATA", "RIFF/WAVE"),
    (b"RIFF\x10\0\0\0WAVE", "RIFF/WAVE"),
])
def test_invalid_wav_is_rejected(voice_assets, contents, message):
    directory, pet = voice_assets
    _write_voice(directory, [_clip()])
    (directory / "voice_first.wav").write_bytes(contents)
    with pytest.raises(ValueError, match=message):
        load_voice_pack(directory, pet)


def test_wav_size_limit_is_inclusive(voice_assets):
    directory, pet = voice_assets
    _write_voice(directory, [_clip()])
    with (directory / "voice_first.wav").open("r+b") as audio:
        audio.truncate(8 * 1024 * 1024)
        assert load_voice_pack(directory, pet).clips[0].id == "first"
        audio.truncate(8 * 1024 * 1024 + 1)
    with pytest.raises(ValueError, match="8 MiB"):
        load_voice_pack(directory, pet)


def test_voice_wav_must_exist_and_cannot_be_a_symlink(voice_assets, monkeypatch):
    directory, pet = voice_assets
    _write_voice(directory, [_clip("missing")])
    with pytest.raises(ValueError, match="regular WAV"):
        load_voice_pack(directory, pet)

    _write_voice(directory, [_clip()])
    audio = directory / "voice_first.wav"
    audio.unlink()
    try:
        audio.symlink_to(directory / "voice_second.wav")
    except (OSError, NotImplementedError):
        # Windows can deny symlink creation without developer mode.
        _write_wav(audio)
        original = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda path: path == audio or original(path))
    assert audio.is_file()
    with pytest.raises(ValueError, match="link"):
        load_voice_pack(directory, pet)


def test_voice_selector_matches_context_and_avoids_repeating_text(voice_assets):
    directory, pet = voice_assets
    _write_voice(directory, [
        _clip(actions=["hello"], forms=["default"], triggers=["interaction"]),
        _clip("second", category="alert", triggers=["interaction"]),
        _clip("third", actions=["hello"], triggers=["interaction"], text=_clip()["text"]),
        _clip("fourth", actions=["hello"], triggers=["interaction"], weight=0),
    ])
    pack = load_voice_pack(directory, pet)
    selector = VoiceClipSelector(rng=Random(2))
    assert selector.select(pack, form_id="other", clip_id="first") is None
    assert selector.select(pack, form_id="default", trigger="transition") is None
    assert selector.select(pack, form_id="default", clip_id="fourth").id == "fourth"
    assert selector.select(pack, form_id="default", action_id="hello", trigger="interaction").category == "greeting"
    assert selector.select(pack, form_id="default", action_id="hello", trigger="interaction").id == "second"
    assert selector.select(pack, form_id="default", category="alert").id == "second"


def test_voice_selector_exhausts_recent_history_alternatives(voice_assets):
    directory, pet = voice_assets
    _write_voice(directory, [_clip(weight=100), _clip("second", weight=100), _clip("third", weight=1)])
    pack = load_voice_pack(directory, pet)
    selector = VoiceClipSelector(rng=Random(3), history_size=4)
    choices = [selector.select(pack, form_id="default").id for _ in range(4)]
    assert len(set(choices[:3])) == 3
    assert choices[2] != choices[3]


def test_click_prefers_positive_click_tags_and_falls_back_within_form(voice_assets):
    directory, pet = voice_assets
    _write_voice(directory, [
        _clip(triggers=["click"]),
        _clip("second", actions=["talkGentle"]),
        _clip("third", triggers=["interaction"], actions=["talkAlert"]),
        _clip("fourth", triggers=["click"], forms=["default"]),
    ])
    pack = load_voice_pack(directory, pet)
    selector = VoiceClipSelector(rng=Random(2))

    def click(pack):
        return selector.select(pack, form_id="other", action_id="hello", trigger="click").id

    assert click(pack) == "first"
    assert click(pack) in {"second", "third"}
    disabled = replace(pack.clips[0], weight=0)
    fallback = replace(pack, clips=(disabled, *pack.clips[1:]))
    assert {click(fallback), click(fallback)} == {"second", "third"}


def test_click_fallback_rotates_through_matching_and_other_lines_before_repeating(voice_assets):
    directory, pet = voice_assets
    _write_voice(directory, [
        _clip(actions=["hello"], triggers=["interaction"]),
        _clip("second", actions=["hello"], triggers=["interaction"]),
        _clip("third", actions=["talkAlert"], triggers=["interaction"], weight=100),
        _clip("fourth", weight=0, actions=["hello"], triggers=["interaction"]),
    ])
    pack = load_voice_pack(directory, pet)
    selector = VoiceClipSelector(rng=Random(7))
    choices = [
        selector.select(pack, form_id="default", action_id="hello", trigger="click").id for _ in range(5)
    ]
    assert set(choices[:2]) == {"first", "second"}
    assert choices[2] == "third"
    assert choices[3] in {"first", "second"} and choices[4] == "third"
    assert selector.select(pack, form_id="default", clip_id="fourth", action_id="hello").id == "fourth"


def test_click_fallback_gives_the_full_pool_a_turn_when_matches_outnumber_history(tmp_path):
    matches = tuple(
        VoiceClipDefinition(f"match{i}", tmp_path / f"match{i}.wav", f"Match {i}", "click", 1000,
                            actions=("smile",), triggers=("interaction",))
        for i in range(5)
    )
    other = replace(matches[0], id="unmatched", text="Unmatched", actions=("wave",), weight=100)
    pack = VoicePackDefinition(tmp_path / "voice.json", (other, *matches))
    selector = VoiceClipSelector(rng=Random(7))

    assert selector.select(pack, form_id="default", action_id="smile", trigger="click") in matches
    assert selector.select(pack, form_id="default", action_id="smile", trigger="click") == other
    assert selector.select(pack, form_id="default", action_id="smile", trigger="click") in matches


@pytest.mark.parametrize("action_id", [None, "unknown"])
def test_click_without_action_match_keeps_form_category_and_weight_filters(tmp_path, action_id):
    line = VoiceClipDefinition("line", tmp_path / "line.wav", "Here", "alert", 1000, forms=("current",))
    pack = VoicePackDefinition(tmp_path / "voice.json", (
        replace(line, id="wrong_form", forms=("other",), weight=100),
        replace(line, id="wrong_category", category="click", weight=100),
        replace(line, id="disabled", weight=0),
        line,
    ))
    selector = VoiceClipSelector(rng=Random(7))
    assert selector.select(pack, form_id="current", category="alert", trigger="click", action_id=action_id) == line


def test_speaking_mapping_priority_and_reference_validation(voice_assets):
    directory, pet = voice_assets
    mappings = {
        "forms": {"default": "talkGentle"},
        "categories": {"greeting": "talkPlayful"},
        "formCategories": {"default": {"greeting": "talkAlert"}},
    }
    _write_voice(directory, [_clip(speakingAction="talkCustom")], speakingActions=mappings)
    voice = load_voice_pack(directory, pet)
    clip, = voice.clips
    assert voice.resolve_speaking_action(clip, "default", "hello") == "talkCustom"
    clip = replace(clip, speaking_action=None)
    assert voice.resolve_speaking_action(clip, "default", "hello") == "talkAlert"
    assert voice.resolve_speaking_action(clip, "other", "hello") == "talkPlayful"
    clip = replace(clip, category="alert")
    assert voice.resolve_speaking_action(clip, "default", "hello") == "talkGentle"
    assert voice.resolve_speaking_action(clip, "other", "hello") == "hello"
    assert voice.resolve_speaking_action(clip, "other") is None
    with pytest.raises(TypeError):
        voice.form_category_actions["default"]["greeting"] = "hello"

    _write_voice(directory, [_clip()], speakingActions={"forms": {"missing": "talkGentle"}})
    with pytest.raises(ValueError, match="speakingActions"):
        load_voice_pack(directory, pet)


def test_schema_8_voice_settings_migrate_persist_and_keep_sfx_independent(tmp_path):
    store = SettingsStore(tmp_path / "settings.ini")
    store.path.write_text("[settings]\nschema_version=8\nsound_enabled=false\n", encoding="utf-8")
    migrated = store.load()
    assert migrated.schema_version == 11
    assert migrated.voice_enabled and migrated.voice_subtitles_enabled and migrated.voice_autoplay_enabled
    assert migrated.voice_volume == 0.85
    assert not migrated.sound_enabled
    updated = replace(migrated, voice_enabled=False, voice_subtitles_enabled=False, voice_autoplay_enabled=False,
                      voice_volume=0.23)
    store.save(updated)
    assert store.load() == updated
    store.save(replace(updated, voice_volume=float("nan")))
    assert store.load().voice_volume == 0.85
    store.save(replace(updated, voice_volume=2.0))
    assert store.load().voice_volume == 1.0


def test_native_menu_voice_capability_is_independent_of_sfx():
    menu = MenuController(lambda: AppSettings(), lambda: False, lambda command: None,
                          voice_available_supplier=lambda: True)
    assert {"说句话", "角色语音", "语音字幕"} <= set(menu.flattened_labels())
    assert "动作音效" not in menu.flattened_labels()


def test_voice_only_pet_hub_and_popover_dispatch_voice_commands(qapp, monkeypatch):
    pet = PetRegistry._load_definition(resource_root() / "pets" / "nangongwan", is_bundled=True)
    app, *_ = _controller(qapp, pet_registry=_StaticPetRegistry(pet), settings=AppSettings(pet_id=pet.pet_id))
    dispatched = []
    monkeypatch.setattr(app, "dispatch_menu", dispatched.append)
    try:
        assert app.catalog.has_voice and not app.catalog.has_audio
        assert "角色语音" in capabilities(pet)
        app.ui.open_popover(app.window.body_global_rect().center().toPoint())
        popover = app.ui.popover
        assert popover.findChild(QAbstractButton, "sound") is None
        for name in ("speak", "voice_enabled", "voice_subtitles_enabled"):
            popover.findChild(QAbstractButton, name).click()
        assert dispatched == [
            MenuCommand("speak"),
            MenuCommand("toggle", False, "voice_enabled"),
            MenuCommand("toggle", False, "voice_subtitles_enabled"),
        ]

        hub = app.ui.open_hub("behavior")
        assert hub.findChild(QAbstractButton, "sound_enabled") is None
        hub.findChild(QAbstractButton, "voice_preview").click()
        hub.findChild(QAbstractButton, "voice_autoplay_enabled").click()
        volume = hub.findChild(QSlider, "voice_volume")
        assert (volume.minimum(), volume.maximum(), volume.value()) == (0, 100, 85)
        volume.setSliderDown(True)
        volume.setSliderPosition(40)
        volume.setSliderPosition(35)
        assert len(dispatched) == 5
        volume.setSliderDown(False)
        assert dispatched[3:] == [
            MenuCommand("speak"),
            MenuCommand("toggle", False, "voice_autoplay_enabled"),
            MenuCommand("voice_volume", 0.35),
        ]
    finally:
        app.shutdown()
        app.window.close()


class _CapturedSignal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def disconnect(self, slot):
        self.slots.remove(slot)

    def emit(self, *args):
        for slot in tuple(self.slots):
            slot(*args)


class _VoiceBackend:
    def __init__(self):
        self.playbackStateChanged = _CapturedSignal()
        self.mediaStatusChanged = _CapturedSignal()
        self.errorOccurred = _CapturedSignal()
        self.events = []
        self.playing = False
        self.volume = None

    def setSource(self, source):
        self.events.append(("source", source))

    def setVolume(self, volume):
        self.volume = volume

    def play(self):
        self.playing = True
        self.playbackStateChanged.emit(QMediaPlayer.PlaybackState.PlayingState)

    def stop(self):
        self.events.append(("stop", None))
        self.playing = False
        self.playbackStateChanged.emit(QMediaPlayer.PlaybackState.StoppedState)


class _SoundEffect:
    def __init__(self):
        self.playing = False
        self.volume = None

    def setVolume(self, value):
        self.volume = value

    def setLoopCount(self, count):
        assert count == 1

    def play(self):
        self.playing = True

    def stop(self):
        self.playing = False


class _VoiceEffect(_SoundEffect):
    Status = QSoundEffect.Status

    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.playingChanged = _CapturedSignal()
        self.statusChanged = _CapturedSignal()
        self.url = QUrl()
        self.state = self.Status.Null
        self.events = []

    def setSource(self, url):
        self.events.append(("source", url))
        self.url = url
        self.state = self.Status.Null if url.isEmpty() else self.Status.Loading
        self.statusChanged.emit()
        self.playingChanged.emit()

    def source(self):
        return self.url

    def status(self):
        return self.state

    def isPlaying(self):
        return self.playing

    def play(self):
        self.events.append(("play", self.state))

    def start_audio(self):
        self.state = self.Status.Ready
        self.statusChanged.emit()
        self.playing = True
        self.playingChanged.emit()

    def stop(self):
        self.events.append(("stop", None))
        super().stop()
        self.playingChanged.emit()


@pytest.fixture
def wav_effects(monkeypatch):
    effects = []

    class RecordingEffect(_VoiceEffect):
        def __init__(self, owner):
            super().__init__(owner)
            effects.append(self)

    monkeypatch.setattr(voice_module, "QSoundEffect", RecordingEffect)
    monkeypatch.setattr(voice_module, "_audio_available", lambda: True)
    return effects


class _Bubble:
    def __init__(self):
        self.text = ""
        self.fades = []

    def show_text(self, text):
        self.text = text

    def dismiss(self, *, fade=False):
        self.text = ""
        self.fades.append(fade)


def test_action_sfx_and_voice_play_simultaneously_with_independent_mute_and_gain(
    qapp, voice_assets, monkeypatch, wav_effects,
):
    directory, pet = voice_assets
    _write_voice(directory, [_clip(volume=0.5)], defaults={"volume": 0.8})
    voice = load_voice_pack(directory, pet)
    player = VoicePlayer()
    controller = VoiceController(player=player)
    controller.configure(AppSettings(voice_volume=0.6))

    sfx = ActionAudioPlayer()
    effect = _SoundEffect()
    monkeypatch.setattr(sfx, "_detect_backend", lambda: True)
    monkeypatch.setattr(sfx, "_get_or_create_wav_effect", lambda path: effect)
    sfx_path = directory / "voice_second.wav"
    sfx.play(sfx_path, volume=0.75)
    assert controller.speak(voice, form_id="default")
    backend, = wav_effects
    backend.start_audio()
    assert backend.playing and effect.playing
    assert backend.volume == pytest.approx(0.24)
    assert effect.volume == 0.75

    controller.configure(AppSettings(voice_volume=0.25))
    assert backend.volume == pytest.approx(0.1)
    assert effect.volume == 0.75
    sfx.set_enabled(False)
    assert backend.playing and not effect.playing
    sfx.set_enabled(True)
    sfx.play(sfx_path, volume=0.4)
    controller.configure(AppSettings(voice_enabled=False))
    assert not backend.playing and effect.playing
    assert effect.volume == 0.4
    controller.release_media()
    sfx.stop()


def test_wav_player_reuses_effect_and_ignores_interrupted_callbacks(qapp, tmp_path, wav_effects):
    first_file, second_file = tmp_path / "first.WAV", tmp_path / "second.wav"
    for path in (first_file, second_file):
        _write_wav(path)
    player = VoicePlayer()
    completed = []

    def play(path):
        return player.play(path, volume=2, duration_ms=2400, on_finished=lambda *args: completed.append(args))

    player.set_volume(0.1)
    player.release_media()
    assert not wav_effects
    first = play(first_file)
    effect, = wav_effects
    assert effect.owner is player
    assert effect.volume == 1
    assert effect.events[-1] == ("play", QSoundEffect.Status.Loading)
    assert player.busy and not completed
    effect.start_audio()
    playing, = effect.playingChanged.slots
    status, = effect.statusChanged.slots

    second = play(second_file)
    assert second > first
    assert wav_effects == [effect]
    assert Path(effect.url.toLocalFile()) == second_file
    assert effect.url.hasFragment()
    assert effect.events[-4:] == [
        ("stop", None), ("source", QUrl()),
        ("source", effect.url), ("play", QSoundEffect.Status.Loading),
    ]
    first_file.unlink()
    effect.state = QSoundEffect.Status.Error
    status()
    playing()
    player._timeout(first)
    assert player.busy and not completed
    player.set_volume(-1)
    assert effect.volume == 0
    effect.state = QSoundEffect.Status.Loading
    effect.playing = True
    effect.playingChanged.emit()
    effect.state = QSoundEffect.Status.Ready
    effect.statusChanged.emit()
    effect.playing = False
    effect.statusChanged.emit()
    assert player.busy and not completed
    effect.playingChanged.emit()
    assert not player.busy and completed == [(second, True)]
    assert effect.url.isEmpty() and not effect.playingChanged.slots and not effect.statusChanged.slots
    second_file.unlink()


@pytest.mark.parametrize("failed_step", ["volume", "source"])
def test_v06_unopened_new_voice_source_keeps_the_previous_uncleared_path(
    qapp, tmp_path, monkeypatch, wav_effects, failed_step,
):
    previous, candidate = tmp_path / "previous" / "voice.wav", tmp_path / "candidate" / "voice.wav"
    for path in (previous, candidate):
        path.parent.mkdir()
        _write_wav(path)
    player = VoicePlayer()

    def play(path):
        return player.play(path, volume=1, duration_ms=1_000, on_finished=lambda *_: None)

    assert play(previous) is not None
    effect, = wav_effects
    set_source = effect.setSource

    def reject_source(url):
        if url.isEmpty() or Path(url.toLocalFile()) == candidate:
            raise OSError("injected voice source failure")
        return set_source(url)

    def reject_volume(_volume):
        raise OSError("injected voice volume failure")

    with monkeypatch.context() as patch:
        patch.setattr(effect, "setSource", reject_source)
        player.release_media()
        if failed_step == "volume":
            patch.setattr(effect, "setVolume", reject_volume)
        assert play(candidate) is None
        assert Path(effect.source().toLocalFile()) == previous
        with pytest.raises(OSError, match="injected voice source failure"):
            player.release_pending_pack_media(previous.parent)

    player.release_pending_pack_media(previous.parent)
    assert effect.source().isEmpty()


def test_v06_voice_start_superseded_during_volume_change_keeps_new_source(qapp, tmp_path, monkeypatch, wav_effects):
    first, superseded, replacement = (tmp_path / f"{name}.wav" for name in ("first", "old", "replacement"))
    for file in (first, superseded, replacement):
        _write_wav(file)
    player = VoicePlayer()

    def play(file):
        return player.play(file, volume=1, duration_ms=1_000, on_finished=lambda *_: None)

    assert play(first) is not None
    effect, = wav_effects
    set_volume = effect.setVolume

    def reenter(_value):
        monkeypatch.setattr(effect, "setVolume", set_volume)
        assert play(replacement) is not None

    monkeypatch.setattr(effect, "setVolume", reenter)
    assert play(superseded) is None
    assert player.busy and Path(effect.source().toLocalFile()) == replacement
    player.release_media()


def test_wav_load_failure_and_watchdog_release_the_source(qapp, tmp_path, wav_effects, monkeypatch):
    path = tmp_path / "clip.wav"
    _write_wav(path)
    player = VoicePlayer()
    completed = []

    def play():
        return player.play(path, volume=1, duration_ms=2500, on_finished=lambda *args: completed.append(args))

    token = play()
    effect, = wav_effects
    timer, = player.findChildren(QTimer)
    assert timer.isActive() and timer.interval() == 4000
    # Some Qt backends report isPlaying=True for a request still loading.
    effect.playing = True
    effect.playingChanged.emit()
    timer.timeout.emit()
    assert completed == [(token, False)] and effect.url.isEmpty()
    assert not timer.isActive()

    token = play()
    effect.start_audio()
    timer.timeout.emit()
    assert completed[-1] == (token, False) and effect.url.isEmpty()

    set_source = effect.setSource

    def reject(url):
        set_source(url)
        if not url.isEmpty():
            effect.state = QSoundEffect.Status.Error
            effect.statusChanged.emit()

    monkeypatch.setattr(effect, "setSource", reject)
    token = play()
    assert completed[-1] == (token, False) and effect.url.isEmpty()
    assert effect.events[-1] == ("source", QUrl())
    assert not player.busy and not timer.isActive()


def test_switching_between_wav_and_default_media_player_releases_each_source(
    qapp, tmp_path, wav_effects, monkeypatch,
):
    wav = tmp_path / "voice.wav"
    _write_wav(wav)
    other = tmp_path / "voice.mp3"
    other.touch()
    media = _VoiceBackend()
    monkeypatch.setattr(voice_module, "_create_backend", lambda owner: (media, media))
    player = VoicePlayer()

    def play(path):
        return player.play(path, volume=0.7, duration_ms=160, on_finished=lambda *_: None)

    assert play(other)
    assert media.playing and not wav_effects
    assert play(wav)
    assert media.events[-2:] == [("stop", None), ("source", QUrl())]
    assert play(other)
    effect, = wav_effects
    assert effect.url.isEmpty() and media.playing
    player.release_media()
    assert not media.playing


def _check_windows_wav(path):
    """Run in a fresh process so Qt selects the requested multimedia backend."""
    app = QApplication([])
    if not QMediaDevices.audioOutputs():
        sys.exit(77)
    player = VoicePlayer()
    elapsed = QElapsedTimer()
    completed = []

    def play(file):
        elapsed.start()
        return player.play(
            file, volume=0.1, duration_ms=2400,
            on_finished=lambda token, success: completed.append((token, success, elapsed.elapsed())),
        )

    token = play(path)
    assert token is not None
    effect, = player.findChildren(QSoundEffect)
    assert effect.thread() == app.thread()
    while player.busy and elapsed.elapsed() < 6000:
        QTest.qWait(15)
    assert len(completed) == 1, completed
    finished_token, succeeded, elapsed_ms = completed[0]
    assert (finished_token, succeeded) == (token, True), completed
    assert 2100 <= elapsed_ms <= 3500, f"2400 ms WAV completed at {elapsed_ms} ms"
    assert effect.source().isEmpty()
    path.unlink()

    interrupted = path.with_name("interrupt.wav")
    assert play(interrupted) is not None
    while elapsed.elapsed() < 2000 and not (effect.isPlaying() and effect.status() == QSoundEffect.Status.Ready):
        QTest.qWait(15)
    assert effect.isPlaying() and effect.status() == QSoundEffect.Status.Ready
    old_sample = QSoundEffect(app)
    old_sample.setSource(effect.source())
    while elapsed.elapsed() < 2500 and not old_sample.isLoaded():
        QTest.qWait(15)
    assert old_sample.isLoaded()

    player.release_media()
    assert not player.busy and len(completed) == 1
    interrupted.with_name("replacement.wav").replace(interrupted)
    replacement_token = play(interrupted)
    while player.busy and elapsed.elapsed() < 3500:
        QTest.qWait(15)
    assert len(completed) == 2, completed
    finished_token, succeeded, replacement_ms = completed[1]
    assert (finished_token, succeeded) == (replacement_token, True), completed
    assert 350 <= replacement_ms <= 1700, f"600 ms replacement WAV completed at {replacement_ms} ms"
    interrupted.unlink()
    print(f"{elapsed_ms} ms, replacement {replacement_ms} ms")


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows audio and file sharing")
def test_windows_wav_plays_full_duration_and_unlocks_both_files(tmp_path):
    path = tmp_path / "natural.WAV"
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 48_000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\0\0" * 115_200)
    path.with_name("interrupt.wav").write_bytes(path.read_bytes())
    with wave.open(str(path.with_name("replacement.wav")), "wb") as audio:
        audio.setparams((1, 2, 48_000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\0\0" * 28_800)
    probe = subprocess.run(
        [sys.executable, "-c", "from test_voice_system import _check_windows_wav; "
         "from pathlib import Path; import sys; _check_windows_wav(Path(sys.argv[1]))", str(path)],
        cwd=Path(__file__).parent,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path),
             "QT_QPA_PLATFORM": "windows", "QT_MEDIA_BACKEND": "windows"},
        timeout=30, capture_output=True, text=True, errors="replace",
    )
    if probe.returncode == 77:
        pytest.skip("Qt found no Windows audio output device")
    assert probe.returncode == 0, probe.stdout + probe.stderr
    assert not path.exists() and not path.with_name("interrupt.wav").exists()
    print(f"WAV playback completed in {probe.stdout.strip()}")


def test_reusable_voice_player_rejects_stale_end_error_state_and_timeout(qapp, voice_assets):
    directory, _pet = voice_assets
    backend = _VoiceBackend()
    allocations = []

    def allocate(owner):
        allocations.append(owner)
        return backend, backend

    player = VoicePlayer(backend_factory=allocate)
    completed = []

    def play(clip):
        return player.play(
            directory / f"voice_{clip}.wav", volume=0.75, duration_ms=160,
            on_finished=lambda token, success: completed.append((token, success)),
        )

    player.set_volume(0.2)
    player.release_media()
    assert not allocations
    first = play("first")
    state, = backend.playbackStateChanged.slots
    status, = backend.mediaStatusChanged.slots
    error, = backend.errorOccurred.slots
    second = play("second")
    assert allocations == [player]
    assert second > first
    state(QMediaPlayer.PlaybackState.StoppedState)
    status(QMediaPlayer.MediaStatus.EndOfMedia)
    status(QMediaPlayer.MediaStatus.InvalidMedia)
    error(QMediaPlayer.Error.FormatError, "late error")
    player._timeout(first)
    assert player.utterance_id == second
    assert player.busy and backend.playing
    assert not completed

    backend.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    assert completed == [(second, True)]
    assert not player.busy
    assert backend.events[-2:] == [("stop", None), ("source", QUrl())]
    third = play("first")
    assert third > second
    backend.errorOccurred.emit(QMediaPlayer.Error.ResourceError, "current error")
    assert completed == [(second, True), (third, False)]
    assert not player.busy
    assert allocations == [player]
    fourth = play("first")
    player._timeout(fourth)
    assert completed[-1] == (fourth, True)


@pytest.mark.parametrize("enabled", [True, False], ids=["audio-unavailable", "muted"])
def test_subtitle_only_fallback_keeps_speaking_until_declared_duration(qtbot, voice_assets, enabled):
    directory, pet = voice_assets
    _write_voice(directory, [_clip(speakingAction="talkGentle", durationMs=240)])
    voice = load_voice_pack(directory, pet)
    allocations = []
    player = VoicePlayer(backend_factory=lambda owner: allocations.append(owner))
    bubble = _Bubble()
    started, stopped = [], []
    controller = VoiceController(
        player=player, bubble=bubble, now_ms=lambda: 10,
        start_speaking=lambda action, token: started.append((action, token)), stop_speaking=stopped.append,
    )
    controller.configure(AppSettings(voice_enabled=enabled, voice_subtitles_enabled=True))
    assert controller.speak(voice, form_id="default")
    assert controller.busy and not player.busy
    assert bubble.text == voice.clips[0].text
    assert len(allocations) == int(enabled)
    assert started == [("talkGentle", controller.utterance_id)]
    assert controller._fallback_timer.isActive()
    assert controller._fallback_timer.interval() == 240
    qtbot.waitUntil(lambda: not controller.busy, timeout=2000)
    assert stopped == [started[0][1]]
    assert bubble.text == "" and bubble.fades[-1]


def test_audio_error_falls_back_to_remaining_subtitle_time(qtbot, voice_assets):
    directory, pet = voice_assets
    _write_voice(directory, [_clip(durationMs=500)])
    voice = load_voice_pack(directory, pet)
    backend = _VoiceBackend()
    bubble = _Bubble()
    now = [100]
    player = VoicePlayer(backend_factory=lambda owner: (backend, backend))
    controller = VoiceController(player=player, bubble=bubble, now_ms=lambda: now[0])
    assert controller.speak(voice, form_id="default")
    now[0] += 300
    backend.errorOccurred.emit(QMediaPlayer.Error.FormatError, "bad audio")
    assert controller.busy and bubble.text == voice.clips[0].text
    assert not player.busy
    assert controller._fallback_timer.isActive()
    assert controller._fallback_timer.interval() == 200
    qtbot.waitUntil(lambda: not controller.busy, timeout=2000)
    assert bubble.text == ""


def test_autoplay_respects_busy_and_cooldown_and_manual_speech_replaces(qapp, voice_assets):
    directory, pet = voice_assets
    _write_voice(directory, [_clip(triggers=["interaction"]), _clip("second")])
    voice = load_voice_pack(directory, pet)
    backend = _VoiceBackend()
    now = [100]
    bubble = _Bubble()
    player = VoicePlayer(backend_factory=lambda owner: (backend, backend))
    controller = VoiceController(player=player, bubble=bubble, now_ms=lambda: now[0])

    def autoplay():
        return controller.speak(voice, form_id="default", trigger="interaction", autoplay=True)

    assert voice.cooldown_ms == 25_000
    assert autoplay()
    token = controller.utterance_id
    assert not autoplay()
    assert controller.speak(voice, form_id="default", clip_id="second")
    assert controller.utterance_id > token
    assert bubble.text == voice.clips[1].text
    backend.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    assert not controller.busy and not autoplay()
    now[0] += voice.cooldown_ms
    controller.configure(AppSettings(voice_autoplay_enabled=False))
    assert not autoplay()
    controller.configure(AppSettings())
    assert autoplay()
    controller.release_media()


class _BodyAnchor(QWidget):
    def body_global_rect(self):
        bounds = self.rect().adjusted(38, 12, -8, -6)
        return QRect(self.mapToGlobal(bounds.topLeft()), bounds.size())


def test_speech_bubble_is_click_through_nonactivating_and_clamps_around_pet_body(qapp, qtbot):
    pet = _BodyAnchor()
    qtbot.addWidget(pet)
    work_area = qapp.primaryScreen().availableGeometry()
    pet.resize(100, 80)
    pet.move(work_area.center())
    pet.show()
    bubble = SpeechBubbleWindow(pet)
    qtbot.addWidget(bubble)
    for flag in (
        Qt.WindowType.Tool, Qt.WindowType.FramelessWindowHint, Qt.WindowType.WindowStaysOnTopHint,
        Qt.WindowType.WindowTransparentForInput, Qt.WindowType.WindowDoesNotAcceptFocus,
    ):
        assert bubble.windowFlags() & flag == flag
    assert bubble.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert bubble.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    assert bubble.focusPolicy() == Qt.FocusPolicy.NoFocus

    bubble.show_text("桌面灵伴向你问好。")
    assert bubble.isVisible()
    assert work_area.contains(bubble.geometry())
    assert bubble.geometry().bottom() < pet.body_global_rect().top()
    assert abs(bubble.geometry().center().x() - pet.body_global_rect().center().x()) <= 1
    initial_height = bubble.height()
    bubble.show_text("桌面灵伴向你问好。" * 12)
    assert bubble.height() > initial_height
    pet.move(QPoint(work_area.left() - 30, work_area.top() - 18))
    assert work_area.contains(bubble.geometry())
    pet.move(work_area.center())
    pet.resize(145, 130)
    assert bubble.geometry().bottom() < pet.body_global_rect().top()
    assert abs(bubble.geometry().center().x() - pet.body_global_rect().center().x()) <= 1

    pet.hide()
    assert not bubble.isVisible()
    pet.show()
    assert bubble.isVisible()
    bubble.dismiss(fade=True)
    qtbot.waitUntil(lambda: not bubble.isVisible(), timeout=1500)


class _VisibleHeadAnchor(QWidget):
    def body_global_rect(self):
        return QRect(self.mapToGlobal(self.rect().topLeft()), self.size())

    def visible_body_global_rect(self):
        # Simulate 160px empty transparent headroom above the character's actual head.
        bounds = self.rect().adjusted(60, 160, -60, -10)
        return QRect(self.mapToGlobal(bounds.topLeft()), bounds.size())


def test_speech_bubble_anchors_to_visible_opaque_head_ignoring_transparent_headroom(qapp, qtbot):
    pet = _VisibleHeadAnchor()
    qtbot.addWidget(pet)
    work_area = qapp.primaryScreen().availableGeometry()
    pet.resize(300, 500)
    pet.move(work_area.center().x() - 150, work_area.top() + 80)
    pet.show()
    bubble = SpeechBubbleWindow(pet)
    qtbot.addWidget(bubble)
    bubble.show_text("这便是天南的月色吗？")
    assert bubble.isVisible()
    head_top = pet.visible_body_global_rect().top()
    # Bubble sits snugly ~8-12px right above the visible head, NOT floating 160px higher at body_global_rect().top()!
    gap = head_top - bubble.geometry().bottom()
    assert 4 <= gap <= 20
    assert bubble.geometry().top() > pet.body_global_rect().top()


def test_speech_bubble_repeated_reanchor_never_mutates_work_area_or_collapses(qapp, qtbot):
    """Regression: work.adjust() previously shrank cached _screen_areas by 6px/call until height collapsed to 1px."""
    pet = _VisibleHeadAnchor()
    qtbot.addWidget(pet)
    work_area = qapp.primaryScreen().availableGeometry()
    pet.resize(300, 500)
    pet.move(work_area.center().x() - 150, work_area.top() + 80)
    pet.show()
    bubble = SpeechBubbleWindow(pet)
    qtbot.addWidget(bubble)
    text = "所以我一定要闯过去，哪怕是永坠于此，小女子也认了。"
    bubble.show_text(text)
    initial_geom = QRect(bubble.geometry())
    initial_areas = [QRect(area) for area in (bubble._screen_areas or [])]
    assert initial_geom.height() >= 30

    for i in range(200):
        # Force a real reanchor layout pass every iteration (simulating repeated speaks / frame paints)
        bubble.show_text(text if i % 2 == 0 else "当年与前辈分别后，我尝试寻找过前辈。")
    bubble.show_text(text)

    assert bubble.geometry() == initial_geom
    assert [QRect(area) for area in (bubble._screen_areas or [])] == initial_areas
    assert bubble.height() >= 30
