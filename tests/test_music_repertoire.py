"""Tests for form-scoped music repertoire, shuffle, voice ducking, and custom user imports."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from random import Random
from unittest.mock import MagicMock, Mock

import pytest
from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QAbstractButton, QFileDialog, QListWidget

from app_support import FakeHook, FakeStartup, FakeTray, MemorySettingsStore, _StaticPetRegistry
from multiform_app_support import _multiform_definition
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.audio_player import ActionAudioPlayer
from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import ActionId, PetSequenceDefinition, PetSequenceStep
from shiyi_desktop_pet.music_controller import MusicController
from shiyi_desktop_pet.music_pack import (
    FormMusicDefinition,
    GLOBAL_MUSIC_FORM_ID,
    GLOBAL_MUSIC_PET_ID,
    MusicPackDefinition,
    MusicTrackDefinition,
    UserMusicLibrary,
    load_builtin_music_library,
    load_music_pack,
)
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.render_resources import DecodeBudgetExceeded
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings, InstanceSettings
from shiyi_desktop_pet.voice_pack import VoiceClipDefinition, VoicePackDefinition
from shiyi_desktop_pet.voice_player import VoicePlayer


class _FakeMediaPlayer:
    def __init__(self) -> None:
        self.sources: list[str] = []
        self.playing = False
        self.paused = False
        self.play_count = 0
        self._callbacks = []

        class _Sig:
            def __init__(self, cbs):
                self._cbs = cbs

            def connect(self, fn):
                self._cbs.append(fn)

            def disconnect(self, fn):
                self._cbs.remove(fn)

        self.mediaStatusChanged = _Sig(self._callbacks)

    def setSource(self, url) -> None:
        self.sources.append(url.toLocalFile() if hasattr(url, "toLocalFile") else str(url))

    def play(self) -> None:
        self.play_count += 1
        self.playing = True
        self.paused = False

    def pause(self) -> None:
        self.playing = False
        self.paused = True

    def stop(self) -> None:
        self.playing = False
        self.paused = False


class _FakeAudioOutput:
    def __init__(self) -> None:
        self.volume = 1.0

    def setVolume(self, v: float) -> None:
        self.volume = float(v)


class _PlaybackSignals(QObject):
    mediaStatusChanged = Signal(object)
    playbackStateChanged = Signal(object)
    errorOccurred = Signal(object, str)

    def __init__(self):
        super().__init__()
        self.url = QUrl()
        self.status = QMediaPlayer.MediaStatus.NoMedia
        self.state = QMediaPlayer.PlaybackState.StoppedState
        self.position_ms = 0
        self.seek = []
        self.on_play = None

    def source(self):
        return self.url

    def setSource(self, url):
        self.url = url
        self.status = QMediaPlayer.MediaStatus.LoadedMedia if not url.isEmpty() else QMediaPlayer.MediaStatus.NoMedia
        self.position_ms = 0

    def playbackState(self):
        return self.state

    def mediaStatus(self):
        return self.status

    def set_state(self, state):
        self.state = state
        self.playbackStateChanged.emit(state)

    def end(self):
        self.status = QMediaPlayer.MediaStatus.EndOfMedia
        self.mediaStatusChanged.emit(self.status)

    def stop(self):
        self.set_state(QMediaPlayer.PlaybackState.StoppedState)

    def play(self):
        if self.on_play is not None:
            self.on_play()
        else:
            self.set_state(QMediaPlayer.PlaybackState.PlayingState)

    def pause(self):
        self.set_state(QMediaPlayer.PlaybackState.PausedState)

    def position(self):
        return self.position_ms

    def setPosition(self, position):
        self.position_ms = position
        self.seek.append(position)


@pytest.fixture
def signalled_music(qapp, tmp_path):
    directory = tmp_path / "pack"
    directory.mkdir()
    first = MusicTrackDefinition("first", "First", directory / "first.ogg")
    second = MusicTrackDefinition("second", "Second", directory / "second.ogg")
    third = MusicTrackDefinition("third", "Third", tmp_path / "third.ogg")
    for track in (first, second, third):
        track.file.write_bytes(b"OggS")
    player = _PlaybackSignals()
    music = MusicController(
        UserMusicLibrary(tmp_path / "user"), builtin_tracks=(third,),
        backend_factory=lambda _: (player, _FakeAudioOutput()),
    )
    music.configure(sound_enabled=True, form_music_mode="music_library")
    pack = MusicPackDefinition(directory / "music.json", {
        "form": FormMusicDefinition("form", "Form", (first, second), shuffle=False),
    })
    music.sync_context("pet", "form", pack)
    assert music.playing and music.current_track is first and music.holds_form("main")
    try:
        yield music, player, first, second, third
    finally:
        music.release_media()


def test_v26_unexpected_stopped_releases_live_form_after_event_turn(signalled_music, qtbot):
    music, player, *_ = signalled_music
    owner = music.owner
    failures = []
    music.formTrackFailed.connect(lambda *args: failures.append(args))
    player.stop()
    assert music.playing and music.owner is owner
    qtbot.waitUntil(lambda: music.owner is None, timeout=1000)
    assert not music.playing and not music.holds_form("main")
    assert music.current_track is None and player.source().isEmpty()
    assert failures == [(owner, owner.track_token)]


@pytest.mark.parametrize("next_step", ["play", "blocked", "backend_error", "reentrant"])
def test_v26_stopped_then_end_advances_or_retires_owner(signalled_music, qtbot, next_step):
    music, player, _, second, third = signalled_music
    owner = music.owner
    if next_step in ("blocked", "reentrant"):
        music._path_blocked = lambda path: path == second.file
    if next_step == "backend_error":
        def fail():
            raise OSError("next track could not play")

        player.on_play = fail
    if next_step == "reentrant":
        def switch():
            music.stateChanged.disconnect(switch)
            assert music.play_track(third.id)

        music.stateChanged.connect(switch)
    player.stop()
    player.end()
    # Flush an eventual StoppedState confirmation, including callbacks for the old owner.
    processed = []
    QTimer.singleShot(0, lambda: processed.append(True))
    qtbot.waitUntil(lambda: bool(processed))
    if next_step in ("play", "reentrant"):
        assert music.playing and music.owner is not owner
        assert music.current_track is (second if next_step == "play" else third)
    else:
        assert not music.playing and not music.holds_form("main")
        assert music.owner is None and music.current_track is None


def test_v26_late_stop_and_end_cannot_overtake_rapid_switch_or_pause(signalled_music, qtbot):
    music, player, first, second, third = signalled_music
    late_end, late_state = [callback for _, callback in music._connections[:2]]
    player.stop()
    assert music.play_track(second.id)
    assert music.play_track(third.id)
    owner = music.owner
    late_end(QMediaPlayer.MediaStatus.EndOfMedia)
    late_state(QMediaPlayer.PlaybackState.StoppedState)
    processed = []
    QTimer.singleShot(0, lambda: processed.append(True))
    qtbot.waitUntil(lambda: bool(processed))
    assert music.current_track is third and music.playing and music.owner is owner

    assert music.play_track(first.id)
    player.stop()
    assert music.toggle_paused()
    QTimer.singleShot(0, lambda: processed.append(True))
    qtbot.waitUntil(lambda: len(processed) == 2)
    assert music.current_track is first and music.paused and music.owner is not None


@pytest.mark.parametrize("paused", [False, True])
def test_v26_pack_recovery_keeps_owner_pause_and_position(signalled_music, qtbot, paused):
    music, player, first, second, _ = signalled_music
    if paused:
        assert music.toggle_paused()
    owner = music.owner
    player.position_ms = 317
    blocked = {first.file, second.file}
    music.suspend_pack_media(first.file.parent, blocked.__contains__)
    assert player.source().isEmpty() and music.owner is owner
    assert music.paused is paused and not music.playing
    assert not music.play_track(second.id)
    assert music.owner is owner and music.paused is paused
    blocked.clear()
    music.resume_pack_media()
    if paused:
        assert music.paused and not music.playing and player.seek == []
        assert music.toggle_paused()
    assert music.playing and music.owner is owner and player.seek == [317]


def test_v26_reentrant_pack_resume_fences_prior_backend_failure(signalled_music):
    music, player, first, *_ = signalled_music
    owner = music.owner
    music.suspend_pack_media(first.file.parent, lambda _: False)

    def failing_play():
        player.on_play = None
        player.set_state(QMediaPlayer.PlaybackState.PlayingState)
        raise OSError("old backend call failed after synchronous recovery")

    def reswap():
        music.stateChanged.disconnect(reswap)
        music.suspend_pack_media(first.file.parent, lambda _: False)
        music.resume_pack_media()

    music.stateChanged.connect(reswap)
    player.on_play = failing_play
    music.resume_pack_media()
    assert music.owner is owner and music.current_track is first and music.playing


def test_v26_second_pack_suspend_carries_position_through_loading(signalled_music, monkeypatch):
    music, player, first, *_ = signalled_music
    owner = music.owner
    player.position_ms = 317
    music.suspend_pack_media(first.file.parent, lambda _: False)
    set_source = player.setSource

    def load(url):
        set_source(url)
        if not url.isEmpty():
            player.status = QMediaPlayer.MediaStatus.LoadingMedia

    monkeypatch.setattr(player, "setSource", load)
    music.resume_pack_media()
    assert not music.playing and player.position() == 0
    music.suspend_pack_media(first.file.parent, lambda _: False)
    music.resume_pack_media()
    assert music.owner is owner and player.seek == []
    player.status = QMediaPlayer.MediaStatus.LoadedMedia
    player.mediaStatusChanged.emit(player.status)
    assert music.playing and music.owner is owner and player.seek == [317]


def test_v26_resume_failed_source_releases_form_owner(signalled_music):
    music, player, first, *_ = signalled_music
    music.suspend_pack_media(first.file.parent, lambda _: False)
    assert music.holds_form("main")
    first.file.unlink()
    music.resume_pack_media()
    assert not music.playing and not music.holds_form("main")
    assert music.owner is None and music.current_track is None
    assert player.source().isEmpty()


def _attach_music_pack(tmp_path: Path, definition):
    pack_dir = definition.manifest_path.parent
    t1 = pack_dir / "music_bufan.ogg"
    t2 = pack_dir / "music_luoyun.ogg"
    t1.write_bytes(b"OggS-fake-1")
    t2.write_bytes(b"OggS-fake-2")
    manifest = {
        "schemaVersion": 1,
        "forms": {
            "whiteFox": {
                "label": "抚琴曲库",
                "autoplay": True,
                "shuffle": True,
                "volume": 0.8,
                "duckVolume": 0.25,
                "allowCustomImport": True,
                "tracks": [
                    {"id": "bufan", "title": "问道不凡", "file": t1.name, "artist": "古筝"},
                    {"id": "luoyun", "title": "落云烟雨", "file": t2.name, "artist": "古筝"},
                ],
            }
        },
    }
    (pack_dir / "music.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    loaded = load_music_pack(pack_dir, definition)
    assert loaded is not None
    return replace(definition, music_pack=loaded)


@pytest.fixture
def music_desktop(qapp, tmp_path, monkeypatch):
    apps = []
    clock = [0]

    def open_desktop(definition, *, settings=None, empty=False):
        player = _FakeMediaPlayer()
        audio = Mock(spec=ActionAudioPlayer)
        voice = Mock(spec=VoicePlayer)
        app = DesktopPetApplication(
            qapp,
            settings_store=MemorySettingsStore(settings or AppSettings(
                pet_id=definition.pet_id, gaze_enabled=False, wander_enabled=False,
                autonomous_actions_enabled=False, form_music_mode="music_library",
            )),
            startup_manager=FakeStartup(), pet_registry=_StaticPetRegistry(definition),
            hook_factory=FakeHook, tray_factory=FakeTray, voice_player=voice, audio_player=audio,
            auto_check_updates=False, random=Random(7),
        )
        apps.append(app)
        monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
        app.music._library = UserMusicLibrary(tmp_path / "user_music")
        app.music._backend_factory = lambda _owner: (player, _FakeAudioOutput())
        if empty:
            app.music.set_builtin_tracks(())
        app.start(startup=True)
        for pet in app.instances.values():
            pet.animation_timer.stop()
        return app, player, audio, voice

    yield open_desktop, clock
    for app in reversed(apps):
        app.shutdown()


def _with_music_residence(tmp_path):
    definition = _attach_music_pack(tmp_path, _multiform_definition(tmp_path))
    form = "whiteFox"
    config = replace(definition.music_pack.for_form(form), trigger_actions=("foxResident",))
    return replace(
        definition,
        music_pack=replace(definition.music_pack, forms={form: config}),
        transformations=tuple(
            replace(change, min_duration_ms=10_000, max_duration_ms=10_000)
            for change in definition.transformations
        ),
    )


def _open_actions_synchronously(pet, monkeypatch):
    monkeypatch.setattr(pet, "_start_when_ready", lambda action, owner, start, **kw: start())
    monkeypatch.setattr(pet, "_sync_animation_timer_pacing", lambda: None)


def _open_songyu_music(music_desktop, qtbot, *, resident):
    open_desktop, clock = music_desktop
    definition = PetRegistry(resource_root() / "pets", None).refresh().by_id("songyu")
    app, player, *_ = open_desktop(definition, settings=AppSettings(
        pet_id="songyu", gaze_enabled=False, wander_enabled=False, autonomous_actions_enabled=False,
        voice_enabled=False, voice_subtitles_enabled=False, form_music_mode="music_library",
        form_switch_mode="instant", auto_form_switch_enabled=True,
    ))
    pet = app.primary_instance
    if resident:
        assert pet.trigger_transformation("enterGuzheng", manual=False)
        qtbot.waitUntil(lambda: pet.timeline.action == "summonGuzheng")
        clock[0] = pet.catalog.spec("summonGuzheng").cycle_ms
        pet._animation_tick()
        qtbot.waitUntil(lambda: pet.timeline.action == "guzhengPlay")
        assert pet.multiform.playing_resident
    else:
        pet._request_form("guzheng")
        qtbot.waitUntil(lambda: pet.timeline.action == "guzhengIdle" and pet._pending_transaction is None)
    assert pet.stable_form_id == "guzheng" and pet.holding_form_for_song
    assert player.play_count == 1
    return app, pet, player, clock


def _finish_track_during_click(app, pet, player, qtbot, monkeypatch, *, held=False):
    # Control only the delayed delivery. Ownership, click dispatch and playback all run live.
    retries = []

    class Timers(QTimer):
        @staticmethod
        def singleShot(delay, *args):
            if getattr(args[-1], "func", None) == app._form_track_finished:
                assert delay >= 25 and args[0] is pet
                retries.append(args[-1])
            else:
                QTimer.singleShot(delay, *args)

    point = pet.window._scaled_body_rect.center().toPoint()
    assert pet.window.body_hit_test(point)
    if held:
        qtbot.mousePress(pet.window, Qt.MouseButton.LeftButton, pos=point)
    else:
        qtbot.mouseClick(pet.window, Qt.MouseButton.LeftButton, pos=point)
    assert pet.window.body_click_pending
    owner = app.music.owner
    with monkeypatch.context() as patch:
        patch.setattr("shiyi_desktop_pet.app.QTimer", Timers)
        ended, = player._callbacks
        ended(QMediaPlayer.MediaStatus.EndOfMedia)
    assert app.music.is_finished_track(owner, owner.track_token)
    retry, = retries
    return owner, retry


@pytest.mark.parametrize("held", [False, True])
def test_song_end_before_resident_boundary_keeps_click_and_retires_only_after_action(
    music_desktop, qtbot, monkeypatch, held,
):
    app, pet, player, clock = _open_songyu_music(music_desktop, qtbot, resident=True)
    end = pet.timeline.started_ms + pet.catalog.spec("guzhengPlay").cycle_ms
    clock[0] = end - 20
    started = pet._timeline_serial
    owner, retry = _finish_track_during_click(app, pet, player, qtbot, monkeypatch, held=held)
    clock[0] = end
    pet._animation_tick()
    assert player.play_count == 1 and app.music.is_finished_track(owner, owner.track_token)
    assert pet.window.body_click_pending and pet.stable_form_id == "guzheng"
    if held:
        # A short click is still inside the authored cooldown. Holding through
        # its end makes the same musical action eligible for the random click.
        clock[0] = pet.timeline.started_ms + pet.catalog.definition("guzhengPlay").cooldown_ms
        pet._animation_tick()
        point = pet.window._scaled_body_rect.center().toPoint()
        qtbot.mouseRelease(pet.window, Qt.MouseButton.LeftButton, pos=point)
        assert pet.window.body_click_pending
    pet.window._single_click_timer.stop()
    pet.window._confirm_single_click()
    qtbot.waitUntil(lambda: pet._timeline_serial > started)
    retry()
    assert pet._timeline_serial == started + 1
    assert pet.timeline.action == ("guzhengPlay" if held else "guzhengIdle")
    assert not pet.multiform.exit_requested and player.play_count == 1
    clock[0] += 10_000
    pet._animation_tick()
    qtbot.waitUntil(lambda: pet.timeline.action == "dismissGuzheng")
    clock[0] += 10_000
    pet._animation_tick()
    qtbot.waitUntil(lambda: pet.stable_form_id == "default")
    assert player.play_count == 1 and app.music.owner is None


@pytest.mark.parametrize("explicit_replay", [False, True])
def test_song_end_retry_does_not_cancel_an_accepted_guzheng_opening(
    music_desktop, qtbot, monkeypatch, explicit_replay,
):
    app, pet, player, clock = _open_songyu_music(music_desktop, qtbot, resident=False)
    owner, retry = _finish_track_during_click(app, pet, player, qtbot, monkeypatch)
    pet.window._single_click_timer.stop()
    pet.window._confirm_single_click()
    opening = pet._pending_transaction
    assert opening is not None and opening.action == "guzhengPlay"
    retry()
    assert pet._pending_transaction is opening and not pet.multiform.exit_requested
    qtbot.waitUntil(lambda: pet.timeline.action == "guzhengPlay" and pet._pending_transaction is None)
    assert player.play_count == 1 and app.music.is_finished_track(owner, owner.track_token)
    if explicit_replay:
        pet._digit_pressed(4)
        qtbot.waitUntil(lambda: player.play_count == 2)
        assert app.music.owner.track_token > owner.track_token
        retry()
    clock[0] += 10_000
    pet._animation_tick()
    if explicit_replay:
        assert pet.stable_form_id == "guzheng" and pet.holding_form_for_song
        assert not pet.multiform.exit_requested and player.play_count == 2
    else:
        qtbot.waitUntil(lambda: pet.timeline.action == "dismissGuzheng")
        assert player.play_count == 1


@pytest.mark.parametrize("outcome", ["complete", "hide", "decode_error", "replay"])
def test_song_end_protects_form_until_exit_or_explicit_replay(music_desktop, qtbot, outcome):
    app, pet, player, clock = _open_songyu_music(music_desktop, qtbot, resident=True)
    app.dispatch_menu(MenuCommand("toggle", True, "autonomous_actions_enabled"))
    owner = app.music.owner
    end = pet.timeline.started_ms + pet.catalog.spec("guzhengPlay").cycle_ms
    clock[0] = end - 20
    ended, = player._callbacks
    ended(QMediaPlayer.MediaStatus.EndOfMedia)
    clock[0] = end
    pet._animation_tick()
    opening = pet._pending_transaction
    assert opening is not None and opening.action == "dismissGuzheng"
    generation = pet._preloader.generation
    if outcome == "replay":
        pet._digit_pressed(4)
        qtbot.waitUntil(lambda: player.play_count == 2)
        pet._on_preload_finished(generation, opening, None)
        assert app.music.owner.track_token > owner.track_token and pet.holding_form_for_song
        assert app.music.pending_form_restore(pet.instance_id) is None
        assert pet.timeline.action == "guzhengPlay" and not pet.multiform.exit_requested
        return
    if outcome == "decode_error":
        # A failed exit must not immediately resubmit the same failing decode.
        pet._on_preload_finished(generation, opening, DecodeBudgetExceeded("no capacity"))
        assert pet._pending_transaction is None and not pet.multiform.exit_requested
        assert app.music.pending_form_restore(pet.instance_id) == owner
        clock[0] = 28_863
        pet._autonomous_not_before_ms = clock[0]
        pet._autonomous_timeout()
        qtbot.waitUntil(lambda: pet.timeline.action == "guzhengPlay" and pet._pending_transaction is None)
        assert player.play_count == 1 and app.music.owner is None
        return
    if outcome == "hide":
        clock[0] += 10
        pet.window.hide()
        assert pet._pending_transaction is None and pet.stable_form_id == "guzheng"
        pet.window.show()
    qtbot.waitUntil(lambda: pet.timeline.action == "dismissGuzheng")
    pet._on_preload_finished(generation, opening, None)

    # Deliver an already scheduled autonomous timeout past the music action's cooldown.
    serial = pet._timeline_serial
    clock[0] = 28_863
    pet._autonomous_not_before_ms = clock[0]
    pet._autonomous_timeout()
    qtbot.waitUntil(lambda: pet._pending_transaction is None)
    assert player.play_count == 1 and app.music.owner is None
    assert pet.timeline.action == "dismissGuzheng" and pet._timeline_serial == serial
    assert app.music.pending_form_restore(pet.instance_id) == owner
    pet._animation_tick()
    qtbot.waitUntil(lambda: pet.stable_form_id == "default")
    assert app.music.pending_form_restore(pet.instance_id) is None
    assert player.play_count == 1


def test_scale_cancelling_click_opening_resumes_pending_song_exit(music_desktop, qtbot, monkeypatch):
    app, pet, player, clock = _open_songyu_music(music_desktop, qtbot, resident=False)
    owner, retry = _finish_track_during_click(app, pet, player, qtbot, monkeypatch)
    pet.window._single_click_timer.stop()
    pet.window._confirm_single_click()
    generation, opening = pet._preloader.generation, pet._pending_transaction
    assert opening is not None and opening.action == "guzhengPlay"
    retry()
    assert pet._pending_transaction is opening and app.music.is_finished_track(owner, owner.track_token)
    pet.preview_scale(pet.scale_percent + 10)
    assert pet._pending_transaction is not opening
    pet._on_preload_finished(generation, opening, None)
    qtbot.waitUntil(lambda: pet._pending_transaction is None)
    assert pet.timeline.action == "dismissGuzheng"
    started = pet._timeline_serial
    pet.clear_scale_preview()
    retry()
    assert pet._timeline_serial == started and pet._pending_transaction is None
    clock[0] += 20_000
    pet._animation_tick()
    qtbot.waitUntil(lambda: pet.stable_form_id == "default")
    assert app.music.pending_form_restore(pet.instance_id) is None and player.play_count == 1


def test_hidden_song_end_waits_for_its_own_pet_without_blocking_another_library(music_desktop, qtbot):
    app, first, player, clock = _open_songyu_music(music_desktop, qtbot, resident=False)
    other = app.add_instance_for_testing("second", pet_id="songyu")
    first.window.hide()
    assert first._visual_suspended
    old = app.music.owner
    ended, = player._callbacks
    ended(QMediaPlayer.MediaStatus.EndOfMedia)
    assert app.music.is_finished_track(old, old.track_token)
    other._request_form("guzheng")
    current = app.music.owner
    assert current is not None and current.instance_id == other.instance_id and player.play_count == 2
    assert app.music.is_finished_track(old, old.track_token)
    first.window.show()
    qtbot.waitUntil(lambda: first.timeline.action == "dismissGuzheng")
    clock[0] += 10_000
    first._animation_tick()
    qtbot.waitUntil(lambda: first.stable_form_id == "default")
    assert not app.music.is_finished_track(old, old.track_token)
    assert app.music.owner == current and other.holding_form_for_song and player.play_count == 2


def test_song_end_during_a_repeated_manual_step_cannot_restart_the_library(
    tmp_path, music_desktop, qtbot,
):
    open_desktop, clock = music_desktop
    definition = _with_music_residence(tmp_path)
    loop = PetSequenceDefinition(
        "musicLoop", "Music loop", True, (PetSequenceStep("foxResident", 2, 0, None, True),),
        current_form_action="foxResident",
    )
    app, player, *_ = open_desktop(replace(definition, sequences=(*definition.sequences, loop)))
    pet = app.primary_instance
    app.dispatch_menu(MenuCommand("form_switch_mode", "instant"))
    pet._request_form("whiteFox")
    assert pet.trigger_sequence("musicLoop", switch_mode="instant")
    qtbot.waitUntil(lambda: pet.timeline.action == "foxResident")
    assert pet._playback.action_audio_manual
    owner = app.music.owner
    ended, = player._callbacks
    ended(QMediaPlayer.MediaStatus.EndOfMedia)
    clock[0] = 100
    pet._animation_tick()
    qtbot.waitUntil(lambda: pet.timeline.started_ms == 100)
    assert pet.timeline.action == "foxResident" and pet._playback.action_audio_manual
    assert app.music.is_finished_track(owner, owner.track_token) and player.play_count == 1
    clock[0] = 200
    pet._animation_tick()
    qtbot.waitUntil(lambda: pet.timeline.action == "changeExit")
    assert not app.music.is_finished_track(owner, owner.track_token) and player.play_count == 1


@pytest.mark.parametrize("manual_entry", [False, True])
def test_form_music_pause_survives_multiple_resident_clips(tmp_path, music_desktop, monkeypatch, manual_entry):
    open_desktop, clock = music_desktop
    app, player, _, _ = open_desktop(_with_music_residence(tmp_path))
    pet = app.primary_instance
    _open_actions_synchronously(pet, monkeypatch)
    assert pet.trigger_transformation("whiteFoxChange", manual=manual_entry)
    clock[0] = 200
    pet._playback.advance_runtime(pet, clock[0])
    assert pet.timeline.action == "foxResident"
    assert pet._playback.action_audio_manual is manual_entry
    assert app.music.playing and pet.holding_form_for_song

    app.dispatch_menu(MenuCommand("music_toggle"))
    paused_state = app.music.owner, app.music.current_track, player.play_count, tuple(player.sources)
    assert app.music.paused and not pet.holding_form_for_song
    for now in (300, 400):
        clock[0] = now
        pet._playback.advance_runtime(pet, now)
        assert pet.timeline.action == "foxResident" and pet.timeline.started_ms == now
        assert pet._playback.action_audio_manual is manual_entry
        assert app.music.paused
        assert (app.music.owner, app.music.current_track, player.play_count, tuple(player.sources)) == paused_state

    app.dispatch_menu(MenuCommand("music_toggle"))
    assert app.music.playing and app.music.current_track is paused_state[1]
    assert player.play_count == paused_state[2] + 1


@pytest.mark.parametrize("scripted", [False, True])
def test_explicit_instrument_action_can_restart_paused_music(tmp_path, music_desktop, monkeypatch, scripted):
    open_desktop, clock = music_desktop
    app, player, _, _ = open_desktop(_with_music_residence(tmp_path))
    pet = app.primary_instance
    _open_actions_synchronously(pet, monkeypatch)
    if scripted:
        pet.trigger_transformation("whiteFoxChange")
        clock[0] = 200
        pet._playback.advance_runtime(pet, clock[0])
        assert pet.multiform.playing_resident
    else:
        app.dispatch_menu(MenuCommand("form_switch_mode", "instant"))
        app.dispatch_menu(MenuCommand("form", "whiteFox"))
        assert not pet.multiform.busy
    assert app.music.playing
    app.dispatch_menu(MenuCommand("music_toggle"))
    play_count = player.play_count
    pet.trigger_action("foxResident")
    assert pet.timeline.action == "foxResident" and app.music.playing
    assert player.play_count == play_count + 1
    assert (pet.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE) is scripted


def test_paused_music_survives_other_pet_autoplay_and_silent_chat(tmp_path, music_desktop, monkeypatch):
    open_desktop, _ = music_desktop
    app, player, audio, voice = open_desktop(_with_music_residence(tmp_path))
    app.dispatch_menu(MenuCommand("form_switch_mode", "instant"))
    first = app.primary_instance
    second = app.spawn_pet(first.pet_id, instance_id="p_2", focus=False)
    for pet in (first, second):
        _open_actions_synchronously(pet, monkeypatch)
        app.dispatch_menu(MenuCommand("form", "whiteFox", instance_id=pet.instance_id))
    assert app.music.owner.instance_id == first.instance_id
    assert app.music.toggle_paused(instance_id=first.instance_id, generation=first.generation)
    paused_owner = app.music.owner
    play_count = player.play_count
    second.trigger_action("foxResident", manual=False)
    first.play_chat_action("foxResident")
    assert first.timeline.action == second.timeline.action == "foxResident"
    assert app.music.owner == paused_owner and app.music.paused and player.play_count == play_count
    audio.play.assert_not_called()
    voice.play.assert_not_called()


@pytest.mark.parametrize("replace_request", [False, True])
def test_queued_instrument_action_can_restart_music_only_at_its_safe_boundary(
    tmp_path, music_desktop, monkeypatch, replace_request,
):
    open_desktop, clock = music_desktop
    definition = _with_music_residence(tmp_path)
    definition = replace(
        definition,
        sequences=(*definition.sequences, PetSequenceDefinition(
            "musicLoop", "Music loop", True, (PetSequenceStep("foxResident", 2, 0, None, True),),
            current_form_action="foxResident",
        )),
        forms=tuple(
            replace(form, interaction_actions=(*form.interaction_actions, "finalPose"))
            if form.key == "whiteFox" else form for form in definition.forms
        ),
    )
    app, player, _, _ = open_desktop(definition)
    pet = app.primary_instance
    _open_actions_synchronously(pet, monkeypatch)
    app.dispatch_menu(MenuCommand("form_switch_mode", "instant"))
    app.dispatch_menu(MenuCommand("form", "whiteFox"))
    app.dispatch_menu(MenuCommand("form_switch_mode", "transition"))
    app.dispatch_menu(MenuCommand("music_toggle"))
    assert pet.trigger_sequence("musicLoop", switch_mode="instant")
    assert pet.multiform.playing_sequence and app.music.paused
    play_count = player.play_count
    pet.trigger_action("foxResident")
    if replace_request:
        pet.trigger_action("finalPose", target_form="whiteFox")
    assert pet.multiform.playing_sequence and app.music.paused
    clock[0] = 100
    pet._playback.advance_runtime(pet, clock[0])
    assert pet.multiform.playing_sequence and app.music.paused
    assert player.play_count == play_count
    clock[0] = 200
    pet._playback.advance_runtime(pet, clock[0])
    assert not pet.multiform.playing_sequence
    if replace_request:
        assert pet.timeline.action == "finalPose" and app.music.paused
        pet.trigger_action("foxResident", manual=False)
        assert app.music.paused and player.play_count == play_count
    else:
        assert pet.timeline.action == "foxResident" and app.music.playing
        assert player.play_count == play_count + 1


def test_paused_form_music_survives_random_action_and_showcase(tmp_path, music_desktop, monkeypatch):
    open_desktop, clock = music_desktop
    app, player, _, _ = open_desktop(_with_music_residence(tmp_path))
    pet = app.primary_instance
    _open_actions_synchronously(pet, monkeypatch)
    app.dispatch_menu(MenuCommand("form_switch_mode", "instant"))
    app.dispatch_menu(MenuCommand("form", "whiteFox"))
    app.dispatch_menu(MenuCommand("music_toggle"))
    owner, track, play_count = app.music.owner, app.music.current_track, player.play_count
    monkeypatch.setattr(pet._playback, "choose_random_action", lambda *args, **kwargs: "foxResident")
    pet.trigger_action(ActionId.RANDOM)
    assert pet.timeline.action == "foxResident" and app.music.paused

    app.dispatch_menu(MenuCommand("showcase"))
    assert pet._playback.showcase_active
    clock[0] = 200
    pet._playback.advance_runtime(pet, clock[0])
    assert pet.stable_form_id == "human" and pet._playback.showcase_active
    assert (app.music.owner, app.music.current_track, player.play_count) == (owner, track, play_count)
    assert app.music.paused


@pytest.mark.parametrize("initially_paused", [False, True])
def test_delayed_instrument_action_cannot_undo_a_newer_pause(
    tmp_path, music_desktop, monkeypatch, initially_paused,
):
    open_desktop, _ = music_desktop
    app, player, _, _ = open_desktop(_with_music_residence(tmp_path))
    pet = app.primary_instance
    app.dispatch_menu(MenuCommand("form_switch_mode", "instant"))
    app.dispatch_menu(MenuCommand("form", "whiteFox"))
    toggle = MenuCommand("music_toggle")
    if initially_paused:
        app.dispatch_menu(toggle)
    pending = []
    monkeypatch.setattr(pet, "_start_when_ready", lambda action, owner, start, **kw: pending.append(start))
    pet.trigger_action("foxResident")
    if initially_paused:
        app.dispatch_menu(toggle)
    app.dispatch_menu(toggle)
    assert app.music.paused
    paused_owner, play_count = app.music.owner, player.play_count
    start, = pending
    start()
    assert pet.timeline.action == "foxResident"
    assert app.music.paused and app.music.owner == paused_owner and player.play_count == play_count


def test_restored_guzheng_registers_silent_music_for_both_instances(music_desktop, monkeypatch):
    open_desktop, _ = music_desktop
    definition = PetRegistry(resource_root() / "pets", None).refresh().by_id("songyu")
    assert definition is not None
    settings = AppSettings(
        pet_id="songyu", form_music_mode="music_library", gaze_enabled=False, wander_enabled=False,
        autonomous_actions_enabled=False,
        instances={instance_id: InstanceSettings(instance_id, "songyu", form_id="guzheng")
                   for instance_id in ("main", "p_2")},
        active_instances=("main", "p_2"),
        primary_instance_id="main",
    )
    app, player, audio, voice = open_desktop(definition, settings=settings)
    first, second = app.instances.values()
    assert player.play_count == 0 and app.music.owner is None
    audio.play.assert_not_called()
    voice.play.assert_not_called()
    for pet in (first, second):
        assert pet.stable_form_id == "guzheng" and pet.timeline.action == "guzhengIdle"
        state = app.ui.state_for(pet.instance_id)
        assert state.has_music and state.has_form_music and state.form_music_tracks
        _open_actions_synchronously(pet, monkeypatch)
    read_library = Mock(side_effect=AssertionError("Music UI must use the registered library snapshot"))
    monkeypatch.setattr(app.music._library, "list_tracks", read_library)
    app.ui._revision(app.ui.state_for(first.instance_id))
    app.ui._revision(app.ui.state_for(second.instance_id))
    read_library.assert_not_called()

    first.trigger_action("guzhengPlay")
    assert first.timeline.action == "guzhengPlay"
    assert app.music.owner.instance_id == first.instance_id and player.play_count == 1
    owner, track = app.music.owner, app.music.current_track
    third = app.spawn_pet(
        "songyu", instance_id="p_3", focus=False,
        placement=InstanceSettings("p_3", "songyu", form_id="guzheng"),
    )
    assert third.stable_form_id == "guzheng" and third.timeline.action == "guzhengIdle"
    assert (app.music.owner, app.music.current_track, player.play_count) == (owner, track, 1)


@pytest.mark.parametrize("route", ["single-ui", "multi-ui", "explicit-id"])
def test_first_song_import_from_empty_global_library(tmp_path, music_desktop, monkeypatch, qtbot, route):
    open_desktop, _ = music_desktop
    definition = _multiform_definition(tmp_path)
    app, player, _, _ = open_desktop(definition, empty=True)
    pet = app.primary_instance if route == "single-ui" else app.spawn_pet(
        definition.pet_id, instance_id="p_2", focus=False,
    )
    source = tmp_path / "First.mp3"
    source.write_bytes(b"ID3-first-song")
    choose = Mock(return_value=([str(source)], ""))
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", choose)
    assert not app.music.tracks and not app.ui.state_for(pet.instance_id).has_music
    assert app.ui.state_for(pet.instance_id).can_import_music
    if route == "explicit-id":
        with qtbot.waitSignal(app.music.importFinished):
            app.dispatch_menu(MenuCommand("music_import", instance_id=pet.instance_id))
    else:
        monkeypatch.setattr(app.music_packs, "all_known_entries", lambda: ())
        hub = app.ui.open_hub("actions", instance_id=pet.instance_id)
        import_button = hub.page.findChild(QAbstractButton, "hubMusicImport")
        assert import_button is not None
        with qtbot.waitSignal(app.music.importFinished):
            import_button.click()
        hub.close()
    choose.assert_called_once()
    assert player.play_count == 1 and app.music.playing
    assert app.music.current_track.is_custom and app.music.current_track.title == "First"
    assert app.music.owner.kind == "manual" and app.music.owner.instance_id is None
    first_track = app.music.current_track
    for instance in app.instances.values():
        app.dispatch_menu(MenuCommand("music_toggle", instance_id=instance.instance_id))
        assert app.music.paused
        app.dispatch_menu(MenuCommand("music_toggle", instance_id=instance.instance_id))
        assert app.music.playing and app.music.current_track is first_track


@pytest.mark.parametrize("invalidate", ["cancel", "generation", "recreated", "other-owner"])
def test_import_revalidates_target_and_owner_after_file_dialog(tmp_path, music_desktop, monkeypatch, invalidate):
    open_desktop, _ = music_desktop
    definition = _with_music_residence(tmp_path)
    app, player, _, _ = open_desktop(definition, empty=True)
    source = tmp_path / "unwanted.mp3"
    source.write_bytes(b"ID3-should-not-copy")
    target = app.spawn_pet(definition.pet_id, instance_id="p_2", focus=False)
    first = app.primary_instance
    app.dispatch_menu(MenuCommand("form_switch_mode", "instant"))

    def select(*args):
        if invalidate == "cancel":
            return [], ""
        if invalidate == "generation":
            target.generation += 1
            target._sync_form_music()
        elif invalidate == "recreated":
            app.close_instance(target.instance_id)
            app.spawn_pet(definition.pet_id, instance_id=target.instance_id, focus=False)
        elif invalidate == "other-owner":
            app.dispatch_menu(MenuCommand("form", "whiteFox", instance_id=first.instance_id))
        return [str(source)], ""

    choose = Mock(side_effect=select)
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", choose)
    command = MenuCommand("music_import", instance_id=target.instance_id)
    app.dispatch_menu(command)
    choose.assert_called_once()
    assert not app.music._library.list_tracks(GLOBAL_MUSIC_PET_ID, GLOBAL_MUSIC_FORM_ID)
    if invalidate == "other-owner":
        assert app.music.owner.instance_id == first.instance_id and player.play_count == 1
        app.dispatch_menu(command)
        choose.assert_called_once()
    else:
        assert app.music.owner is None and player.play_count == 0


def test_music_import_permission_applies_before_opening_dialog(tmp_path, music_desktop, monkeypatch):
    open_desktop, _ = music_desktop
    definition = _with_music_residence(tmp_path)
    config = replace(definition.music_pack.for_form("whiteFox"), allow_custom_import=False)
    definition = replace(definition, music_pack=replace(definition.music_pack, forms={"whiteFox": config}))
    app, _, _, _ = open_desktop(definition, empty=True)
    app.dispatch_menu(MenuCommand("form_switch_mode", "instant"))
    app.dispatch_menu(MenuCommand("form", "whiteFox"))
    choose = Mock(return_value=([], ""))
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", choose)
    app.ui.run(MenuCommand("music_import"), instance_id=app.primary_instance.instance_id)
    choose.assert_not_called()
    assert not app.ui.state_for(app.primary_instance.instance_id).can_import_music


def test_load_music_pack_validates_files_and_rejects_traversal(tmp_path):
    definition = _multiform_definition(tmp_path)
    pack_dir = definition.manifest_path.parent
    (pack_dir / "music.json").write_text(
        json.dumps({
            "schemaVersion": 1,
            "forms": {
                "whiteFox": {
                    "label": "曲库",
                    "tracks": [{"id": "bad", "title": "坏", "file": "../escape.ogg"}],
                }
            },
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="single filename"):
        load_music_pack(pack_dir, definition)

    updated = _attach_music_pack(tmp_path, definition)
    cfg = updated.music_pack.for_form("whiteFox")
    assert cfg is not None and len(cfg.tracks) == 2 and cfg.label == "抚琴曲库"


def test_user_music_library_import_list_and_remove(tmp_path):
    lib = UserMusicLibrary(tmp_path / "music")
    src = tmp_path / "我的凡人古筝.mp3"
    src.write_bytes(b"ID3-fake-mp3-payload")
    imported = lib.import_files("songyu", "guzheng", [src])
    assert len(imported) == 1
    assert imported[0].title == "我的凡人古筝" and imported[0].is_custom is True

    listed = lib.list_tracks("songyu", "guzheng")
    assert len(listed) == 1 and listed[0].id == imported[0].id and listed[0].file.is_file()

    # Reject unsupported extension
    bad = tmp_path / "script.exe"
    bad.write_bytes(b"MZ")
    with pytest.raises(ValueError, match="不支持的音频格式"):
        lib.import_files("songyu", "guzheng", [bad])

    assert lib.remove_track("songyu", "guzheng", imported[0].id) is True
    assert lib.list_tracks("songyu", "guzheng") == ()


def test_form_music_autoplay_shuffle_ducking_import_and_ui(tmp_path, qapp, qtbot):
    definition = _attach_music_pack(tmp_path, _multiform_definition(tmp_path))
    voice = VoicePackDefinition(
        tmp_path / "voice.json",
        (VoiceClipDefinition("hi", tmp_path / "voice_hi.wav", "你好。", "greeting", 1_000),),
    )
    definition = replace(definition, voice_pack=voice)

    fake_player = _FakeMediaPlayer()
    fake_output = _FakeAudioOutput()

    store = MemorySettingsStore(
        replace(
            AppSettings(),
            pet_id=definition.pet_id,
            gaze_enabled=False,
            form_switch_mode="instant",
            form_music_mode="music_library",
        )
    )
    voice_player = Mock(spec=VoicePlayer)
    voice_player.play.return_value = 9
    app = DesktopPetApplication(
        qapp,
        settings_store=store,
        startup_manager=FakeStartup(),
        pet_registry=_StaticPetRegistry(definition),
        hook_factory=FakeHook,
        tray_factory=FakeTray,
        voice_player=voice_player,
        audio_player=Mock(spec=ActionAudioPlayer),
        auto_check_updates=False,
    )
    app.music._library = UserMusicLibrary(tmp_path / "user_music")
    app.music._backend_factory = lambda _owner: (fake_player, fake_output)
    app.music._rng = Random(42)
    try:
        app.start(startup=True)
        app.animation_timer.stop()
        # Default form has no music
        assert not app.music.has_form_music and app.music.current_track is None

        # Entering whiteFox form autoplays a random built-in track
        app.dispatch_menu(MenuCommand("form", "whiteFox"))
        assert app.music.has_form_music and app.music.playing
        first = app.music.current_track
        assert first is not None and fake_player.playing
        base_vol = fake_output.volume
        assert base_vol > 0.0

        # Voice speaking ducks music volume cleanly and restores on finish
        app.dispatch_menu(MenuCommand("speak", {"clip_id": "hi"}))
        assert fake_output.volume < base_vol * 0.5
        voice_player.play.call_args.kwargs["on_finished"](9, True)
        assert abs(fake_output.volume - base_vol) < 1e-6

        # Random next track switches to the other track
        app.dispatch_menu(MenuCommand("music_next"))
        assert app.music.current_track is not None and app.music.current_track.id != first.id

        # Pause & resume toggle
        app.dispatch_menu(MenuCommand("music_toggle"))
        assert app.music.paused and fake_player.paused
        app.dispatch_menu(MenuCommand("music_toggle"))
        assert not app.music.paused and fake_player.playing

        # Start playback when the worker finishes importing a local track.
        custom_mp3 = tmp_path / "仙路漫漫.mp3"
        custom_mp3.write_bytes(b"ID3-custom-track")
        with qtbot.waitSignal(app.music.importFinished):
            app.dispatch_menu(MenuCommand("music_import", [str(custom_mp3)]))
        assert app.music.current_track is not None and app.music.current_track.is_custom
        assert app.music.current_track.title == "仙路漫漫"
        assert len(app.music.tracks) == 3

        # Right-click popover surfaces music controls when in music form
        body = app.window.mapFromGlobal(app.window.body_global_rect().center().toPoint())
        qtbot.mouseClick(app.window, Qt.MouseButton.RightButton, pos=body)
        qapp.processEvents()
        popover = app.ui.popover
        assert popover.findChild(QAbstractButton, "music_next") is not None
        assert popover.findChild(QAbstractButton, "music_toggle") is not None
        assert popover.findChild(QAbstractButton, "music_import") is not None
        popover.close()

        # Hub Actions page shows full repertoire & custom track removal
        hub = app.ui.open_hub("actions")
        qapp.processEvents()
        assert hub.page.findChild(QAbstractButton, "hubMusicNext") is not None
        assert hub.page.findChild(QAbstractButton, f"musicRemove_{app.music.current_track.id}") is not None
        hub.close()

        # Leaving form stops music cleanly
        app.dispatch_menu(MenuCommand("form", definition.default_form))
        assert not app.music.has_form_music and not fake_player.playing
    finally:
        app.shutdown()


def test_builtin_rmji_music_library_loads_all_42_tracks():
    tracks = load_builtin_music_library()
    assert len(tracks) == 42
    vocals = [t for t in tracks if t.category == "vocal"]
    osts = [t for t in tracks if t.category == "ost"]
    assert len(vocals) == 11
    assert len(osts) == 31
    assert all(t.file.is_file() and t.duration_ms > 0 for t in tracks)
    assert any(t.title == "不凡" and "王铮亮" in t.artist for t in vocals)


def test_global_builtin_music_player_and_guzheng_action_guarantee(tmp_path, qapp, qtbot):
    definition = _multiform_definition(tmp_path)
    pack_dir = definition.manifest_path.parent
    # Configure whiteFox as a guzheng-like form backed by the built-in RMJI library + triggerActions
    target_action = next(
        str(a.action_id) for a in definition.actions
        if a.action_id in next(f.interaction_actions for f in definition.forms if f.key == "whiteFox")
    )
    (pack_dir / "music.json").write_text(
        json.dumps({
            "schemaVersion": 1,
            "forms": {
                "whiteFox": {
                    "label": "抚琴曲库 · 凡人仙韵",
                    "useBuiltinLibrary": True,
                    "autoplay": True,
                    "shuffle": True,
                    "volume": 0.65,
                    "duckVolume": 0.22,
                    "allowCustomImport": True,
                    "triggerActions": [target_action],
                    "tracks": [],
                }
            },
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    loaded_music = load_music_pack(pack_dir, definition)
    assert loaded_music is not None
    definition = replace(definition, music_pack=loaded_music)

    fake_player = _FakeMediaPlayer()
    fake_output = _FakeAudioOutput()
    store = MemorySettingsStore(
        replace(
            AppSettings(),
            pet_id=definition.pet_id,
            gaze_enabled=False,
            form_switch_mode="instant",
            form_music_mode="music_library",
        )
    )
    app = DesktopPetApplication(
        qapp,
        settings_store=store,
        startup_manager=FakeStartup(),
        pet_registry=_StaticPetRegistry(definition),
        hook_factory=FakeHook,
        tray_factory=FakeTray,
        voice_player=Mock(spec=VoicePlayer),
        audio_player=Mock(spec=ActionAudioPlayer),
        auto_check_updates=False,
    )
    app.music._library = UserMusicLibrary(tmp_path / "user_music")
    app.music._backend_factory = lambda _owner: (fake_player, fake_output)
    app.music._rng = Random(7)
    try:
        app.start(startup=True)
        app.animation_timer.stop()

        # Global built-in 42-song library is available on EVERY form, without auto-blasting on startup
        assert app.music.has_music and not app.music.has_form_music
        assert len(app.music.tracks) == 42
        assert not app.music.playing and app.music.current_track is None

        # Hub Actions page exposes scrollable 42-track picker + category pills
        hub = app.ui.open_hub("actions")
        qapp.processEvents()
        track_list = hub.page.findChild(QListWidget, "musicTrackList")
        assert track_list is not None and track_list.count() == 42
        hub.choose_music_category("vocal")
        qapp.processEvents()
        assert hub.page.findChild(QListWidget, "musicTrackList").count() == 11
        hub.choose_music_category("ost")
        qapp.processEvents()
        assert hub.page.findChild(QListWidget, "musicTrackList").count() == 31
        hub.close()

        # Entering whiteFox (guzheng-style) auto-picks and plays one of the 42 RMJI tracks
        app.dispatch_menu(MenuCommand("form", "whiteFox"))
        assert app.music.has_form_music and app.music.playing and fake_player.playing
        assert app.music.current_track is not None and app.music.current_track.id.startswith("rmji_")

        # Even if paused, triggering a guzheng action GUARANTEES picking & playing a song!
        app.dispatch_menu(MenuCommand("music_toggle"))
        assert app.music.paused and not fake_player.playing
        app.trigger_action(target_action)
        qtbot.waitUntil(lambda: app.timeline.action == target_action)
        assert app.music.playing and fake_player.playing
        assert app.music.current_track is not None

        # Leaving form auto-stops music that was auto-started by the form
        app.dispatch_menu(MenuCommand("form", definition.default_form))
        assert not app.music.playing and not fake_player.playing

        # User manually starting global RMJI music on default form persists across form changes!
        app.dispatch_menu(MenuCommand("music_select", "rmji_34"))
        assert app.music.playing and app.music.current_track.title == "不凡"
        app.dispatch_menu(MenuCommand("form", "whiteFox"))
        assert app.music.playing and app.music.current_track.title == "不凡"
        app.dispatch_menu(MenuCommand("form", definition.default_form))
        assert app.music.playing and app.music.current_track.title == "不凡"
    finally:
        app.shutdown()


def test_form_music_defaults_to_action_audio_and_music_library_holds_form_until_song_ends(tmp_path, qapp, qtbot):
    from PySide6.QtMultimedia import QMediaPlayer

    definition = _attach_music_pack(tmp_path, _multiform_definition(tmp_path))
    action_wav = tmp_path / "audio_foxResident.wav"
    action_wav.write_bytes(b"RIFF....WAVE")
    definition = replace(
        definition,
        actions=tuple(
            replace(a, audio_path=action_wav) if a.action_id == "foxResident" else a
            for a in definition.actions
        ),
    )

    fake_player = _FakeMediaPlayer()
    fake_output = _FakeAudioOutput()
    action_audio = Mock(spec=ActionAudioPlayer)
    action_audio.play.return_value = True

    store = MemorySettingsStore(
        replace(AppSettings(), pet_id=definition.pet_id, gaze_enabled=False, form_switch_mode="instant")
    )
    app = DesktopPetApplication(
        qapp,
        settings_store=store,
        startup_manager=FakeStartup(),
        pet_registry=_StaticPetRegistry(definition),
        hook_factory=FakeHook,
        tray_factory=FakeTray,
        voice_player=Mock(spec=VoicePlayer),
        audio_player=action_audio,
        auto_check_updates=False,
    )
    app.music._library = UserMusicLibrary(tmp_path / "user_music")
    app.music._backend_factory = lambda _owner: (fake_player, fake_output)
    app.music._rng = Random(9)
    now = [1_000]
    app._now_ms = lambda: now[0]
    try:
        app.start(startup=True)
        app.animation_timer.stop()
        # 1. Default mode is action_audio: entering whiteFox does NOT auto-play library music.
        assert app.settings.form_music_mode == "action_audio"
        app.dispatch_menu(MenuCommand("form", "whiteFox"))
        assert app.music.has_form_music and not app.music.playing and not fake_player.playing
        # Action's own audio plays cleanly in action_audio mode.
        assert app._action_has_dedicated_audio("foxResident")

        # 2. Switching to music_library starts a track and holds the form past its normal deadline.
        app.dispatch_menu(MenuCommand("form_music_mode", "music_library"))
        assert app.settings.form_music_mode == "music_library"
        assert app.music.playing and app.music.holding_form_for_song
        # Even far past residence deadline, due form switch is held while the song is playing!
        now[0] += 600_000
        assert app._playback.try_due_form_switch(app, now[0]) is None
        assert app._current_form() == "whiteFox"

        # 3. Once the full song reaches EndOfMedia, music stops cleanly and exits whiteFox form.
        app.music._on_media_status_changed(QMediaPlayer.MediaStatus.EndOfMedia)
        assert not app.music.playing
        assert app.multiform.exit_requested or app.multiform.busy or app._current_form() == definition.default_form
    finally:
        app.shutdown()
