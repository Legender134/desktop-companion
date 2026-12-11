"""Tests for form-scoped music repertoire, shuffle, voice ducking, and custom user imports."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from random import Random
from unittest.mock import MagicMock, Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractButton, QListWidget

from app_support import FakeHook, FakeStartup, FakeTray, MemorySettingsStore, _StaticPetRegistry
from multiform_app_support import _multiform_definition
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.audio_player import ActionAudioPlayer
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.music_controller import MusicController
from shiyi_desktop_pet.music_pack import (
    FormMusicDefinition,
    MusicPackDefinition,
    MusicTrackDefinition,
    UserMusicLibrary,
    load_builtin_music_library,
    load_music_pack,
)
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.voice_pack import VoiceClipDefinition, VoicePackDefinition
from shiyi_desktop_pet.voice_player import VoicePlayer


class _FakeMediaPlayer:
    def __init__(self) -> None:
        self.sources: list[str] = []
        self.playing = False
        self.paused = False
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

        # Import a custom local track and play immediately
        custom_mp3 = tmp_path / "仙路漫漫.mp3"
        custom_mp3.write_bytes(b"ID3-custom-track")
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
