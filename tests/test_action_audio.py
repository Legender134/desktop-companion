"""Tests for optional per-action audio validation, playback, and menu toggle."""

from __future__ import annotations

import json
import os
import struct
import wave
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QUrl, Signal
from PySide6.QtGui import QImage
from PySide6.QtMultimedia import QMediaPlayer, QSoundEffect
from shiboken6 import isValid

import shiyi_desktop_pet.audio_player as audio_module
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.animation_player import AnimationTimeline
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.audio_arbitration import SfxArbitrator
from shiyi_desktop_pet.audio_player import ActionAudioPlayer
from shiyi_desktop_pet.menu_controller import MenuCommand, MenuController
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.playback_coordinator import _configured_action_duration_ms
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings, SettingsStore

from app_support import FakeHook, FakeStartup, FakeTray, MemorySettingsStore, _StaticPetRegistry, _controller


def _write_tiny_wav(path: Path, frames: int = 800, *, sample: int = 0) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<" + "h" * frames, *([sample] * frames)))


def _write_tiny_webp(path: Path, w: int = 32, h: int = 32) -> None:
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(0x00000000)
    for y in range(4, h - 4):
        for x in range(4, w - 4):
            img.setPixel(x, y, 0xFF4488AA)
    assert img.save(str(path), "WEBP")


def _make_audio_pack(root: Path, audio_entry: dict[str, object]) -> Path:
    pack = root / "audiopet"
    pack.mkdir(parents=True, exist_ok=True)
    _write_tiny_webp(pack / "spritesheet.webp", 64, 64)
    _write_tiny_wav(pack / "audio_greet.wav")
    manifest = {
        "id": "audiopet",
        "displayName": "测试音宠",
        "spriteVersionNumber": 4,
        "defaultForm": "default",
        "iconFrame": {"atlas": "character", "row": 0, "column": 0},
        "atlases": {
            "character": {
                "path": "spritesheet.webp",
                "cellWidth": 32,
                "cellHeight": 32,
            }
        },
        "actions": {
            "idle": {
                "label": "待机",
                "role": "idle",
                "frameCount": 2,
                "frameMs": 120,
                "loop": True,
                "layers": [
                    {
                        "atlas": "character",
                        "row": 0,
                        "startColumn": 0,
                        "anchorX": 16,
                        "anchorY": 30,
                        "hitTest": True,
                    }
                ],
            },
            "moveRight": {
                "label": "右移",
                "role": "move",
                "direction": "right",
                "frameCount": 2,
                "frameMs": 120,
                "loop": True,
                "layers": [
                    {
                        "atlas": "character",
                        "row": 0,
                        "startColumn": 0,
                        "anchorX": 16,
                        "anchorY": 30,
                        "hitTest": True,
                    }
                ],
            },
            "moveLeft": {
                "label": "左移",
                "role": "move",
                "direction": "left",
                "frameCount": 2,
                "frameMs": 120,
                "loop": True,
                "layers": [
                    {
                        "atlas": "character",
                        "row": 0,
                        "startColumn": 0,
                        "anchorX": 16,
                        "anchorY": 30,
                        "hitTest": True,
                    }
                ],
            },
            "greet": {
                "label": "招呼",
                "role": "interaction",
                "frameCount": 2,
                "frameMs": 120,
                "loop": False,
                "layers": [
                    {
                        "atlas": "character",
                        "row": 0,
                        "startColumn": 0,
                        "anchorX": 16,
                        "anchorY": 30,
                        "hitTest": True,
                    }
                ],
                **audio_entry,
            },
        },
        "forms": {
            "default": {
                "label": "默认",
                "idleAction": "idle",
                "moveRightAction": "moveRight",
                "moveLeftAction": "moveLeft",
                "representativeAction": "idle",
                "interactionActions": ["greet"],
            }
        },
    }
    (pack / "pet.json").write_text(json.dumps(manifest), encoding="utf-8")
    return pack


def test_action_audio_loads_and_sets_has_audio(tmp_path: Path):
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    user = tmp_path / "user"
    _make_audio_pack(
        user,
        {"audio": "audio_greet.wav", "audioVolume": 0.85, "audioLoop": False},
    )
    reg = PetRegistry(bundled_root=bundled, user_root=user)
    snap = reg.refresh()
    assert not snap.issues
    pet = snap.by_id("audiopet")
    assert pet is not None
    catalog = AnimationCatalog.load_definition(pet)
    assert catalog.has_audio is True
    greet = catalog.definition("greet")
    assert greet.audio_path == user / "audiopet" / "audio_greet.wav"
    assert greet.audio_volume == 0.85
    assert greet.audio_loop is False
    assert catalog.definition("idle").audio_path is None


def test_action_audio_rejects_path_traversal_and_missing_files(tmp_path: Path):
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    user = tmp_path / "user"
    _make_audio_pack(user, {"audio": "../outside.wav"})
    snap = PetRegistry(bundled_root=bundled, user_root=user).refresh()
    assert snap.by_id("audiopet") is None
    assert snap.issues and "bare .wav, .ogg, or .mp3" in snap.issues[0].message

    _make_audio_pack(user, {"audio": "missing.wav"})
    snap2 = PetRegistry(bundled_root=bundled, user_root=user).refresh()
    assert snap2.by_id("audiopet") is None
    assert snap2.issues and "missing" in snap2.issues[0].message


def test_settings_persists_sound_enabled(tmp_path: Path):
    store = SettingsStore(tmp_path / "settings.ini")
    assert store.load().sound_enabled is True
    store.save(AppSettings(sound_enabled=False))
    assert store.load().sound_enabled is False


def test_menu_shows_sound_toggle_only_when_sound_available():
    dispatched: list[MenuCommand] = []
    silent_menu = MenuController(
        lambda: AppSettings(),
        lambda: False,
        dispatched.append,
        sound_available_supplier=lambda: False,
    )
    assert "动作音效" not in silent_menu.flattened_labels()

    audio_menu = MenuController(
        lambda: AppSettings(),
        lambda: False,
        dispatched.append,
        sound_available_supplier=lambda: True,
    )
    assert "动作音效" in audio_menu.flattened_labels()


def test_timeline_on_start_callback_and_audio_player_safe_noop(tmp_path: Path):
    started: list[object] = []
    timeline = AnimationTimeline(on_start=started.append)
    timeline.start("blowTea", 100)
    timeline.start("idle", 500)
    assert started == ["blowTea", "idle"]

    wav = tmp_path / "test.wav"
    _write_tiny_wav(wav)
    player = ActionAudioPlayer(enabled=True)
    player.play(wav, volume=0.8)
    player.set_enabled(False)
    assert player.enabled is False
    player.stop()


def test_clear_cache_detaches_and_deletes_every_preloaded_songyu_effect(qapp, monkeypatch):
    parent = QObject()
    monkeypatch.setattr(ActionAudioPlayer, "_detect_backend", staticmethod(lambda: True))
    player = ActionAudioPlayer(parent)
    clips = sorted((resource_root() / "pets/songyu").glob("audio_*.wav"))
    assert len(clips) == 10
    for _ in range(3):
        for path in clips:
            player.preload(path)
        effects = parent.findChildren(QSoundEffect)
        assert len(effects) == len(clips)
        player.clear_cache()
        assert parent.findChildren(QSoundEffect) == []
        assert not player._wav_effects and player._active_wav is None
        for effect in effects:
            QCoreApplication.sendPostedEvents(effect, QEvent.Type.DeferredDelete)
            assert not isValid(effect)


def test_clear_cache_releases_the_media_source_before_pack_swap(
    qapp, qtbot, tmp_path, exclusive_read_lock,
):
    path = tmp_path / "clip.wav"
    _write_tiny_wav(path)
    parent = QObject()
    player = ActionAudioPlayer(parent)
    media = QMediaPlayer(parent)
    player._media_player = media
    media.setSource(QUrl.fromLocalFile(str(path)))
    qtbot.waitUntil(lambda: media.mediaStatus() == QMediaPlayer.MediaStatus.LoadedMedia, timeout=5000)

    player.clear_cache()

    assert media.source().isEmpty()
    assert media.mediaStatus() == QMediaPlayer.MediaStatus.NoMedia
    with exclusive_read_lock(path):
        assert path.is_file()


@pytest.fixture
def recording_effect(monkeypatch):
    class RecordingEffect(QObject):
        Loop = QSoundEffect.Loop
        instances = []
        fail_source = None

        def __init__(self, parent):
            super().__init__(parent)
            self.instances.append(self)
            self.playing = False

        def setSource(self, url):
            self.source = Path(url.toLocalFile())
            if self.source == self.fail_source:
                raise RuntimeError("could not set audio source")

        def setVolume(self, volume):
            pass

        def setLoopCount(self, count):
            pass

        def play(self):
            self.playing = True

        def stop(self):
            self.playing = False

    monkeypatch.setattr(audio_module, "QSoundEffect", RecordingEffect)
    monkeypatch.setattr(ActionAudioPlayer, "_detect_backend", staticmethod(lambda: True))
    return RecordingEffect


def test_replacement_wav_uses_new_qt_cache_key_at_the_same_path(
    qapp, tmp_path, monkeypatch, recording_effect,
):
    path = tmp_path / "clip.wav"
    staged_path = tmp_path / "staged.wav"
    _write_tiny_wav(path)
    _write_tiny_wav(staged_path, sample=8192)
    old_info = path.stat()
    os.utime(staged_path, ns=(old_info.st_atime_ns, old_info.st_mtime_ns))
    new_bytes = staged_path.read_bytes()
    old_bytes = path.read_bytes()
    samples_by_url = {}

    def set_source(effect, url):
        effect.url = url
        if not url.isEmpty():
            effect.samples = samples_by_url.setdefault(url, Path(url.toLocalFile()).read_bytes())

    monkeypatch.setattr(recording_effect, "setSource", set_source)
    player = ActionAudioPlayer()
    player.preload(path)
    old_effect, = recording_effect.instances
    assert old_effect.samples == old_bytes
    old_url = old_effect.url
    player.clear_cache()
    assert old_effect.url.isEmpty()

    staged_path.replace(path)
    assert path.stat().st_mtime_ns == old_info.st_mtime_ns
    assert path.stat().st_size == old_info.st_size
    candidate = player.prepare_wav_cache((path,))
    player.install_wav_cache(candidate)

    fresh_effect = candidate[path]
    assert fresh_effect.url != old_url
    assert Path(fresh_effect.url.toLocalFile()) == path
    assert fresh_effect.samples == new_bytes
    player.clear_cache()


def _assert_effect_deleted(effect):
    QCoreApplication.sendPostedEvents(effect, QEvent.Type.DeferredDelete)
    assert not isValid(effect)


def test_failed_cache_preparation_deletes_all_staged_children_and_keeps_playing(
    qapp, tmp_path, recording_effect
):
    old, staged, broken = (tmp_path / name for name in ("old.wav", "staged.wav", "broken.wav"))
    for clip in (old, staged, broken):
        _write_tiny_wav(clip)
    parent = QObject()
    player = ActionAudioPlayer(parent)
    player.play(old, loop=True)
    previous = player._active_wav
    recording_effect.fail_source = broken

    with pytest.raises(RuntimeError, match="could not set audio source"):
        player.prepare_wav_cache((staged, broken))

    assert player._active_wav is previous and previous.playing
    assert player._wav_effects == {old: previous}
    assert parent.findChildren(recording_effect) == [previous]
    for effect in recording_effect.instances[1:]:
        _assert_effect_deleted(effect)


def test_discard_and_install_prepared_cache_have_independent_lifetimes(qapp, tmp_path, recording_effect):
    old, new = tmp_path / "old.wav", tmp_path / "new.wav"
    _write_tiny_wav(old)
    _write_tiny_wav(new)
    parent = QObject()
    player = ActionAudioPlayer(parent)
    player.play(old, loop=True)
    previous = player._active_wav

    staged = player.prepare_wav_cache((new, new))
    candidate = staged[new]
    assert len(staged) == 1
    assert player._active_wav is previous and previous.playing
    player.discard_wav_cache(staged)
    _assert_effect_deleted(candidate)
    assert not staged and previous.playing
    assert parent.findChildren(recording_effect) == [previous]

    staged = player.prepare_wav_cache((new,))
    player.install_wav_cache(staged)
    assert player._wav_effects == staged
    assert player._active_wav is None and not previous.playing
    _assert_effect_deleted(previous)
    assert parent.findChildren(recording_effect) == [staged[new]]


@pytest.mark.parametrize(("enabled", "backend"), ((False, True), (True, False)))
def test_optional_audio_skips_synchronous_warming_when_unavailable(
    tmp_path, recording_effect, monkeypatch, enabled, backend
):
    monkeypatch.setattr(ActionAudioPlayer, "_detect_backend", staticmethod(lambda: backend))
    player = ActionAudioPlayer(enabled=enabled)
    assert player.prepare_wav_cache((tmp_path / "unavailable.wav",)) == {}
    assert not recording_effect.instances


def test_device_probe_retries_at_deadline_and_on_enable(qapp, monkeypatch):
    clock = [0.0]
    probe = Mock(side_effect=[False, False, True, False, True])
    monkeypatch.setattr(audio_module, "monotonic", lambda: clock[0], raising=False)
    monkeypatch.setattr(ActionAudioPlayer, "_detect_backend", staticmethod(probe))
    player = ActionAudioPlayer()

    for _ in range(100):
        assert not player._has_backend()
    probe.assert_called_once()
    clock[0] += 60
    for _ in range(100):
        assert not player._has_backend()
    assert probe.call_count == 2
    clock[0] += 60
    assert player._has_backend() and player._has_backend()
    assert probe.call_count == 3
    player = ActionAudioPlayer()
    assert not player._has_backend()
    player.clear_cache()
    assert player._has_backend()
    probe.side_effect = [False, True]
    player = ActionAudioPlayer()
    assert not player._has_backend()
    player.set_enabled(False)
    player.set_enabled(True)
    assert player._has_backend()
    assert probe.call_count == 7


def test_device_change_signal_invalidates_probe_without_waiting(qapp, monkeypatch):
    class Devices(QObject):
        audioOutputsChanged = Signal()

    monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
    monkeypatch.setattr(audio_module, "QMediaDevices", Devices)
    probe = Mock(side_effect=[False, True])
    monkeypatch.setattr(ActionAudioPlayer, "_detect_backend", staticmethod(probe))
    player = ActionAudioPlayer()
    assert not player._has_backend()
    devices = player._media_devices
    devices.audioOutputsChanged.emit()
    assert player._has_backend()
    assert player._media_devices is devices and probe.call_count == 2


@pytest.fixture
def loading_effect(qapp, monkeypatch, recording_effect):
    class LoadingEffect(recording_effect):
        Status = QSoundEffect.Status
        playingChanged = Signal()
        statusChanged = Signal()

        def __init__(self, parent):
            super().__init__(parent)
            self.current_status = self.Status.Loading

        def status(self):
            return self.current_status

        def isPlaying(self):
            return self.playing

        def play(self):
            super().play()
            self.playingChanged.emit()

        def stop(self):
            super().stop()
            self.playingChanged.emit()

        def ready(self):
            self.current_status = self.Status.Ready
            self.statusChanged.emit()

    monkeypatch.setattr(audio_module, "QSoundEffect", LoadingEffect)
    return LoadingEffect


def test_v23_loading_wav_releases_both_slots_and_music_ducking(qtbot, tmp_path, monkeypatch, loading_effect):
    monkeypatch.setattr(audio_module, "_START_TIMEOUT_MS", 25, raising=False)
    file = tmp_path / "loading.wav"
    file.touch()
    arbiter = SfxArbitrator()
    music = Mock()
    host = SimpleNamespace(voice_arbitrator=SimpleNamespace(active_audio=False), sfx_arbitrator=arbiter, music=music)
    arbiter.activityChanged.connect(lambda: DesktopPetApplication._sync_music_ducking(host))
    players = [ActionAudioPlayer() for _ in range(3)]
    finished = [Mock() for _ in players]

    def start(slot):
        return arbiter.play_sfx(
            str(slot), 0, players[slot], file, volume=1, loop=True, manual=True, on_finished=finished[slot],
        )

    assert start(0) is not None and start(1) is not None
    assert start(2) is None
    music.set_ducked.assert_called_once_with(True)
    effects = loading_effect.instances[-2:]
    assert all(effect.status() == loading_effect.Status.Loading and effect.isPlaying() for effect in effects)
    qtbot.waitUntil(lambda: not arbiter.has_active_sfx(), timeout=1_000)
    assert all(not effect.isPlaying() for effect in effects)
    for callback in finished[:2]:
        callback.assert_called_once()
    music.set_ducked.assert_called_with(False)
    handle = start(2)
    assert handle is not None and arbiter.stop(handle)


@pytest.mark.parametrize("replace_playback", ["stop", "pet-change"])
def test_v24_old_timeout_cannot_stop_a_new_wav_and_ready_loop_keeps_playing(
    tmp_path, loading_effect, replace_playback,
):
    file = tmp_path / "loading.wav"
    file.touch()
    player = ActionAudioPlayer()
    first_finished, current_finished = Mock(), Mock()
    player.set_finished_callback(first_finished)
    assert player.play(file, loop=True)
    old_timeout = player._start_timeout
    assert old_timeout is not None
    if replace_playback == "stop":
        player.stop()
    else:
        player.install_wav_cache(player.prepare_wav_cache((file,)))
    first_finished.assert_called_once()

    player.set_finished_callback(current_finished)
    assert player.play(file, loop=True)
    effect = player._active_wav
    current_timeout = player._start_timeout
    assert current_timeout is not None
    old_timeout()
    assert player._active_wav is effect and effect.isPlaying()
    effect.ready()
    current_timeout()
    current_finished.assert_not_called()
    assert player._active_wav is effect and effect.isPlaying()
    player.clear_cache()
    current_finished.assert_called_once()


@pytest.mark.parametrize("playback", ["loading", "loaded-quiet", "playing"])
def test_v23_media_timeout_releases_only_playback_without_a_playing_state(
    qapp, qtbot, tmp_path, monkeypatch, playback,
):
    monkeypatch.setattr(audio_module, "_START_TIMEOUT_MS", 25)
    file = tmp_path / "clip.ogg"
    file.touch()
    backend = Mock(spec=QMediaPlayer)
    state, status = QMediaPlayer.PlaybackState, QMediaPlayer.MediaStatus
    backend.mediaStatus.return_value = status.LoadingMedia if playback == "loading" else status.LoadedMedia
    backend.playbackState.return_value = state.StoppedState
    player = ActionAudioPlayer()
    monkeypatch.setattr(player, "_has_backend", lambda: True)
    monkeypatch.setattr(player, "_ensure_media_player", lambda: (backend, Mock()))
    finished = Mock()
    player.set_finished_callback(finished)

    def set_source(url):
        assert player._start_timeout is not None and player._start_timer.isActive()
        backend.source.return_value = url

    def begin():
        assert player._start_timeout is not None and player._start_timer.isActive()
        if playback == "playing":
            backend.playbackState.return_value = state.PlayingState
            backend.playbackStateChanged.connect.call_args.args[0](state.PlayingState)

    backend.setSource.side_effect = set_source
    backend.play.side_effect = begin
    assert player.play(file, loop=True)
    if playback == "playing":
        assert player._start_timeout is None and player._active_media is backend
        finished.assert_not_called()
        player.stop()
    else:
        qtbot.waitUntil(lambda: player._active_media is None, timeout=1_000)
        backend.stop.assert_called_once()
        assert backend.play.call_count == int(playback == "loaded-quiet")
    finished.assert_called_once()


@pytest.mark.parametrize("failure", ("window", "tray", "settings"))
def test_pet_menu_failure_discards_staged_audio_and_continues_old_clip(
    qapp, qtbot, tmp_path, monkeypatch, recording_effect, failure
):
    old_root, new_root = tmp_path / "old", tmp_path / "new"
    old_pack = _make_audio_pack(old_root, {"audio": "audio_greet.wav", "audioLoop": True})
    new_pack = _make_audio_pack(new_root, {"audio": "audio_greet.wav"})
    old = PetRegistry(old_root, None).refresh().pets[0]
    target = replace(PetRegistry(new_root, None).refresh().pets[0], pet_id="new_audio", display_name="New Audio")
    parent = QObject()
    player = ActionAudioPlayer(parent)
    store = MemorySettingsStore(AppSettings(pet_id=old.pet_id))
    app = DesktopPetApplication(
        qapp,
        settings_store=store,
        startup_manager=FakeStartup(),
        pet_registry=_StaticPetRegistry(old, target),
        hook_factory=FakeHook,
        tray_factory=FakeTray,
        audio_player=player,
    )
    try:
        app.start(startup=True)
        assert app._audio_warmup.isActive()
        app.trigger_action("greet")
        qtbot.waitUntil(lambda: player._active_wav is not None)
        original_frame = app.window.current_frame
        original_catalog = app.catalog
        original_sound = player._active_wav
        assert original_sound.playing

        def fail(*args, **kwargs):
            raise RuntimeError(f"fault during {failure}")

        with monkeypatch.context() as patch:
            if failure == "window":
                set_catalog = app.window.set_catalog

                def fail_new_catalog(catalog):
                    set_catalog(catalog)
                    if catalog is not original_catalog:
                        fail()

                patch.setattr(app.window, "set_catalog", fail_new_catalog)
            elif failure == "tray":
                set_icon = app.tray.set_companion_icon

                def fail_new_icon(image, name):
                    set_icon(image, name)
                    if name == target.display_name:
                        fail()

                patch.setattr(app.tray, "set_companion_icon", fail_new_icon)
            else:
                patch.setattr(store, "save", fail)

            with pytest.raises(RuntimeError, match=f"fault during {failure}"):
                app.dispatch_menu(MenuCommand("pet", target.pet_id))

        assert app.catalog is app.window._catalog is original_catalog
        assert app.window.current_frame is original_frame
        assert app.timeline.action == "greet"
        assert app.settings.pet_id == old.pet_id
        assert not store.saved
        assert player._active_wav is original_sound and original_sound.playing
        assert player._wav_effects == {old_pack / "audio_greet.wav": original_sound}
        assert parent.findChildren(recording_effect) == [original_sound]
        for effect in recording_effect.instances[1:]:
            _assert_effect_deleted(effect)
        assert app._audio_warmup.isActive()
        preloaded = []
        monkeypatch.setattr(player, "preload", preloaded.append)
        app._audio_warmup.timeout.emit()
        assert preloaded == [old_pack / "audio_greet.wav"]
    finally:
        app.shutdown()


def test_successful_pet_switch_cancels_previous_audio_warmup(qapp, tmp_path, recording_effect):
    old_root, new_root = tmp_path / "old", tmp_path / "new"
    _make_audio_pack(old_root, {"audio": "audio_greet.wav"})
    new_pack = _make_audio_pack(new_root, {"audio": "audio_greet.wav"})
    old = PetRegistry(old_root, None).refresh().pets[0]
    new = replace(PetRegistry(new_root, None).refresh().pets[0], pet_id="new_audio")
    controller, *_ = _controller(
        qapp, settings=AppSettings(pet_id=old.pet_id), pet_registry=_StaticPetRegistry(old, new)
    )
    try:
        controller.start()
        assert controller._audio_warmup.isActive()
        assert not recording_effect.instances

        controller.dispatch_menu(MenuCommand("pet", new.pet_id))
        assert controller.catalog.pet_id == new.pet_id
        assert controller._audio_warmup.isActive()
        assert not recording_effect.instances
        controller._audio_warmup.timeout.emit()
        sources = [effect.source for effect in recording_effect.instances]
        assert sources == [new_pack / "audio_greet.wav"]
    finally:
        controller.shutdown()


def test_bundled_songyu_sequences_and_transformations_route_action_audio(
    qapp, qtbot, monkeypatch, recording_effect
):
    backend_checks = []

    def detect_backend():
        backend_checks.append(True)
        return True

    monkeypatch.setattr(ActionAudioPlayer, "_detect_backend", staticmethod(detect_backend))
    controller, *_ = _controller(
        qapp, settings=AppSettings(pet_id="songyu", gaze_enabled=False, sound_enabled=True)
    )
    clock = [0]
    controller._now_ms = lambda: clock[0]

    def finish(action, clip=None):
        assert controller.current_action == action
        active = controller._audio_player._active_wav
        if clip is None:
            assert active is None
        else:
            assert active.source.name == f"audio_{clip}.wav"
            assert active.playing
        clock[0] += _configured_action_duration_ms(controller.catalog.spec(action))
        controller._advance_manual(clock[0])

    controller.start()
    try:
        assert controller.window.isVisible() and controller._audio_warmup.isActive()
        assert controller._audio_warmup.interval() == 1500
        assert not backend_checks and not recording_effect.instances
        assert "动作音效" in controller.menu_controller.flattened_labels()
        assert not controller.catalog.supports_gaze

        controller.dispatch_menu(MenuCommand("sequence", "flightSortie"))
        for action in ("takeoffRight", "flightCruiseRight", "flightCruiseRight", "landRight"):
            finish(action)
        assert controller.current_action == "idle"

        controller.dispatch_menu(MenuCommand("sequence", "bellFlightSortie"))
        first_playing = controller._audio_player._active_wav
        assert first_playing is not None and first_playing.playing
        assert backend_checks == [True]
        assert recording_effect.instances == [first_playing]

        first_queued = next(controller._catalog_audio_paths(controller.catalog))
        controller._audio_warmup.timeout.emit()
        assert controller._audio_warmup.interval() == 100
        assert len(recording_effect.instances) == 1 + (first_queued != first_playing.source)

        qtbot.waitUntil(lambda: not controller._audio_warmup.isActive())
        sources = {effect.source for effect in recording_effect.instances}
        assert len(recording_effect.instances) == len(sources) == 10
        assert controller._audio_player._active_wav is first_playing
        finish("summonBell", "summonBell")
        for action in ("bellTakeoffRight", "bellFlightCruiseRight", "bellFlightCruiseRight", "bellLandRight"):
            finish(action)
        finish("dismissBell", "dismissBell")
        assert controller.current_action == "idle"

        controller.dispatch_menu(MenuCommand("sequence", "dunguangDash"))
        finish("burstRight", "burstRight")
        qtbot.waitUntil(lambda: controller.current_action == "idle")

        controller.dispatch_menu(MenuCommand("transformation", "enterBell"))
        finish("summonBell", "summonBell")
        assert controller.multiform.current_form == "bell"
        assert controller.catalog.representative_action_for("bell") == "bellWave"
        controller.dispatch_menu(MenuCommand("restore_form"))
        finish("bellWave", "bellWave")
        finish("dismissBell", "dismissBell")
        assert controller.multiform.current_form == "default"

        controller.dispatch_menu(MenuCommand("transformation", "enterGuzheng"))
        finish("summonGuzheng", "summonGuzheng")
        assert controller.multiform.current_form == "guzheng"
        assert controller.current_action == "guzhengPlay"
        playing = controller._audio_player._active_wav
        assert playing.source.name == "audio_guzhengPlay.wav" and playing.playing
        controller.dispatch_menu(MenuCommand("toggle", False, "sound_enabled"))
        assert not playing.playing
        assert controller.current_action == "guzhengPlay"
        controller.dispatch_menu(MenuCommand("restore_form"))
        finish("guzhengPlay")
        finish("dismissGuzheng")
        assert controller.multiform.current_form == "default"
    finally:
        controller.shutdown()


def test_v23_timeout_detaches_source_when_native_stop_raises(tmp_path, loading_effect, monkeypatch):
    file = tmp_path / "stuck.wav"
    file.touch()
    player = ActionAudioPlayer()
    completion = Mock()
    player.set_finished_callback(completion)
    assert player.play(file, loop=True)
    effect = player._active_wav
    calls = []

    def clear(url):
        calls.append(url)
        effect.playing = False

    monkeypatch.setattr(effect, "setSource", clear)
    monkeypatch.setattr(effect, "stop", Mock(side_effect=OSError("stop failed")))
    player._start_timeout()
    assert len(calls) == 1 and calls[0].isEmpty()
    assert not effect.isPlaying() and player._active_wav is None
    completion.assert_called_once()
