"""Fault injection for the physical pack handoff and its logical media owners."""

from contextlib import contextmanager
from concurrent.futures import Future
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread, get_ident
from types import SimpleNamespace
from unittest.mock import Mock
import wave

import pytest
from PySide6.QtCore import QTimer, QUrl
from PySide6.QtMultimedia import QMediaPlayer

from shiyi_desktop_pet import _pack_archive_io, hd_pack_service, voice_envelope
from shiyi_desktop_pet.audio_player import ActionAudioPlayer
from shiyi_desktop_pet.hd_pack_service import PackFileAccess, PackFileChange
from shiyi_desktop_pet.llm_provider import CompletionFinish, TextDelta
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.music_pack import FormMusicDefinition, MusicPackDefinition, MusicTrackDefinition
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.voice_pack import VoiceClipDefinition, VoicePackDefinition
from shiyi_desktop_pet.voice_player import VoicePlayer
from test_music_repertoire import _FakeAudioOutput, _FakeMediaPlayer
from test_settings_v11_and_multipet_lifecycle import desktop


@pytest.mark.parametrize("handoff", ["before-schedule", "before-bind"])
def test_spawn_reserves_pack_directory_before_worker_and_closes_admission_through_handoff(
    desktop, monkeypatch, handoff,
):
    start, _, _ = desktop
    app = start(AppSettings())
    definition = app.primary_instance.definition
    change = PackFileChange(definition.manifest_path.parent.resolve())
    entered, proceed = Event(), Event()
    loads, outstanding, late_reads = [], [], []
    load_catalog = app.pet_registry.load_inspected_catalog
    schedule = app._startup_media

    def inspect(*args):
        loads.append(True)
        entered.set()
        assert proceed.wait(5)
        assert not all(event.is_set() for event in change.release_barriers)
        return load_catalog(*args)

    def hand_over():
        app._release_pack_media(change)
        outstanding.extend(event for event in change.release_barriers if not event.is_set())
        try:
            with pytest.raises(ValueError, match="directory is changing"):
                app._prepare_directory_media(definition, lambda: late_reads.append(True))
        finally:
            proceed.set()

    def on_worker_entry():
        if not entered.is_set():
            QTimer.singleShot(1, on_worker_entry)
        else:
            hand_over()

    def schedule_after_handoff(work):
        hand_over()
        return schedule(work)

    with monkeypatch.context() as patch:
        patch.setattr(app.pet_registry, "load_inspected_catalog", inspect)
        if handoff == "before-schedule":
            patch.setattr(app, "_startup_media", schedule_after_handoff)
        else:
            QTimer.singleShot(0, on_worker_entry)
        try:
            with pytest.raises(ValueError, match="Pack changed during preparation"):
                app.spawn_pet(definition.pet_id, instance_id="p_a9")
        finally:
            proceed.set()
    assert outstanding and all(event.is_set() for event in outstanding)
    assert loads == ([True] if handoff == "before-bind" else [])
    assert not late_reads and "p_a9" not in app.instances
    change.finished.set()
    with pytest.raises(ValueError, match="directory is changing"):
        app._prepare_directory_media(definition, lambda: late_reads.append(True))
    change.rolled_back = True
    app._pack_change_finished(change)
    assert app._prepare_directory_media(definition, lambda: "reopened") == "reopened"


def test_music_menu_removal_drains_off_gui_and_ignores_other_directory_preview(desktop, qtbot, monkeypatch):
    start, _, _ = desktop
    app = start(AppSettings())
    music = app.music_packs.pack_dir("ost")
    music.mkdir(parents=True)
    (music / "song.ogg").write_bytes(b"track")
    preview_dir = app.addon_packs.addon_root / "shiyi" / "preview"
    job = Future()
    assert job.set_running_or_notify_cancel()
    pending = SimpleNamespace(source=SimpleNamespace(manifest=preview_dir / "addon.json",
                                                     atlas=preview_dir / "frame.webp", pet_id="shiyi"))
    app._preview_job = app._pet_snapshot.previews, pending, job
    other = PackFileChange(preview_dir.resolve())
    app._release_pack_media(other)
    assert any(not barrier.is_set() for barrier in other.release_barriers)
    gui = get_ident()
    permit = Event()
    waiting = Event()
    wait = PackFileChange.wait_for_release
    retiring, delete, timed_out, retired = Event(), Event(), Event(), Event()
    rmtree = hd_pack_service.shutil.rmtree

    def pause_retirement(path, *args, **kwargs):
        if Path(path).parent != music.parent:
            return rmtree(path, *args, **kwargs)
        retiring.set()
        if not delete.wait(5):
            timed_out.set()
        try:
            return rmtree(path, *args, **kwargs)
        finally:
            retired.set()

    def capture_wait(change, cancel=None):
        assert get_ident() != gui
        assert not any(barrier in other.release_barriers for barrier in change.release_barriers)
        change.release_barriers += (permit,)
        waiting.set()
        wait(change, cancel)

    monkeypatch.setattr(PackFileChange, "wait_for_release", capture_wait)
    monkeypatch.setattr(hd_pack_service.shutil, "rmtree", pause_retirement)
    try:
        assert app._dispatch_resource_command(MenuCommand("music_pack_remove", target="ost"))
        qtbot.waitUntil(waiting.is_set)
        assert music.is_dir() and app.music_packs.is_busy
        permit.set()
        qtbot.waitUntil(retiring.is_set)
        assert music not in PackFileAccess.retiring_install_directories()
        assert not timed_out.is_set()
        qtbot.waitUntil(lambda: not app.music_packs.is_busy)
        assert not music.exists() and not job.done()
        assert other in app._pack_changes
    finally:
        permit.set()
        delete.set()
        if retiring.is_set():
            assert retired.wait(3)
        job.set_result(None)
        other.rolled_back = True
        other.finished.set()
        app._pack_change_finished(other)


def test_physical_handoff_then_ini_write_failure_keeps_live_chat(desktop, qtbot, monkeypatch):
    start, store, _ = desktop
    app = start(AppSettings(ai_enabled=True, voice_subtitles_enabled=True))
    pet = app.primary_instance
    proceed = Event()

    class StreamingProvider:
        def stream(self, _request, _cancelled):
            yield TextDelta("Current reply")
            assert proceed.wait(5)
            yield CompletionFinish()

    monkeypatch.setattr(app.ai_conversation, "_provider_factory", lambda *_: StreamingProvider())
    assert app.ai_conversation.submit(pet.pet_id, "Read this", instance_id=pet.instance_id)
    change = PackFileChange(pet.catalog.manifest_path.parent.resolve())
    try:
        qtbot.waitUntil(lambda: app.ai_conversation.snapshot(pet.pet_id).partial_text == "Current reply")
        utterance, generation = pet.voice._utterance, pet.generation
        grant = app.voice_arbitrator.active_grant
        ini = store.path.read_bytes()
        assert utterance is not None and utterance.grant is grant
        app._release_pack_media(change)
        qtbot.waitUntil(lambda: all(barrier.is_set() for barrier in change.release_barriers))
        change.finished.set()
        assert pet.voice._utterance is utterance and app.voice_arbitrator.owns(grant)

        replace_path = _pack_archive_io.durable_pack_replace

        def fail_ini(path, destination):
            if destination == store.path:
                assert pet.generation == generation
                assert pet.voice._utterance is utterance and app.voice_arbitrator.owns(grant)
                assert app.ai_conversation.snapshot(pet.pet_id).busy
                raise OSError("injected INI replacement failure")
            return replace_path(path, destination)

        with monkeypatch.context() as patch:
            patch.setattr(_pack_archive_io, "durable_pack_replace", fail_ini)
            with pytest.raises(OSError, match="injected INI replacement failure"):
                app._refresh_pets(notify=False)
        change.rolled_back = True
        app._pack_change_finished(change)
        assert pet.voice._utterance is utterance and app.voice_arbitrator.owns(grant)
        assert pet.generation == generation and store.path.read_bytes() == ini
        assert app.ai_conversation.snapshot(pet.pet_id).busy
    finally:
        proceed.set()
    qtbot.waitUntil(lambda: not app.ai_conversation.snapshot(pet.pet_id).busy)
    assert app.ai_conversation.snapshot(pet.pet_id).messages[-1].content == "Current reply"


class _PositionedMusicPlayer(_FakeMediaPlayer):
    def __init__(self):
        super().__init__()
        self.seek = []

    def position(self):
        return 347

    def setPosition(self, position):
        self.seek.append(position)


def _start_music(app, pet, file, *, form):
    player = _PositionedMusicPlayer()
    music = app.music
    music._backend_factory = lambda _: (player, _FakeAudioOutput())
    music.configure(sound_enabled=True, form_music_mode="music_library")
    track = MusicTrackDefinition("score", "Score", file)
    if form:
        form_id = pet.stable_form_id
        pack = MusicPackDefinition(file.parent / "music.json", {
            form_id: FormMusicDefinition(form_id, "Score", (track,)),
        })
        music.sync_context(pet.pet_id, form_id, pack, instance_id=pet.instance_id, generation=pet.generation)
    else:
        music.set_builtin_tracks((track,))
        assert music.play_track(track.id)
    assert music.playing and music.current_track is track
    return player


@pytest.mark.parametrize("affected", [True, False])
def test_physical_handoff_suspends_only_affected_sources_and_keeps_grants(desktop, tmp_path, affected):
    start, _, _ = desktop
    app = start(AppSettings())
    pet = app.primary_instance
    changed = tmp_path / "changed"
    changed.mkdir()
    media = (changed if affected else tmp_path / "unrelated") / "media"
    media.mkdir(parents=True)
    for name in ("voice.wav", "effect.wav", "score.ogg"):
        (media / name).touch()
    old_music_player = _start_music(app, pet, media / "score.ogg", form=True)
    old_music_event = old_music_player._callbacks[-1]
    owner = app.music.owner

    voice_player = Mock(spec=VoicePlayer, reports_playback_start=True)
    voice_player.play.return_value = 1
    pet.voice._player = voice_player
    pet.voice.voice_enabled = True
    clip = VoiceClipDefinition("voice", media / "voice.wav", "Test voice", "greeting", 2_000)
    assert pet.voice.speak(VoicePackDefinition(media / "voice.json", (clip,)), form_id=pet.stable_form_id)
    old_voice = voice_player.play.call_args.kwargs
    grant = app.voice_arbitrator.active_grant

    sfx_player = Mock(spec=ActionAudioPlayer)
    sfx_player.play.return_value = True
    pet._audio_player = sfx_player
    completed = Mock()
    handle = app.sfx_arbitrator.play_sfx(
        pet.instance_id, pet.generation, sfx_player, media / "effect.wav",
        volume=0.75, loop=True, manual=True, on_finished=completed,
    )
    assert handle is not None
    old_sfx_event = sfx_player.set_finished_callback.call_args.args[0]

    first = PackFileChange(changed)
    second = PackFileChange(media if affected else changed)
    app._release_pack_media(first)
    app._release_pack_media(second)
    assert app.voice_arbitrator.active_grant is grant
    assert app.sfx_arbitrator.has_active_sfx()
    assert app.music.owner is owner
    assert app.music.holds_form(pet.instance_id, pet.generation)
    assert app.music.playing is not affected
    assert voice_player.release_media.call_count == int(affected)
    if affected:
        old_voice["on_finished"](1, True)
        old_sfx_event()
        old_music_event(QMediaPlayer.MediaStatus.InvalidMedia)
    app._restore_pack_changes({first})
    assert voice_player.play.call_count == 1
    assert sfx_player.play.call_count == 1
    assert app.music.playing is not affected
    app._restore_pack_changes({second})
    assert voice_player.play.call_count == 1 + int(affected)
    assert sfx_player.play.call_count == 1 + int(affected)
    assert app.music.playing and app.music.owner is owner
    assert old_music_player.seek == ([347] if affected else [])
    if affected:
        old_voice["on_finished"](1, True)
        old_music_event(QMediaPlayer.MediaStatus.InvalidMedia)
        old_sfx_event()
    completed.assert_not_called()
    assert pet.voice._utterance.grant is grant
    assert app.voice_arbitrator.owns(grant)
    assert app.music.owner is owner
    assert app.sfx_arbitrator.stop(handle)
    completed.assert_called_once()


def test_durable_reload_resumes_a_current_global_music_source(desktop, tmp_path, monkeypatch, qtbot):
    start, store, _ = desktop
    app = start(AppSettings())
    pet = app.primary_instance
    root = tmp_path / "shared-music"
    root.mkdir()
    file = root / "score.ogg"
    file.touch()
    player = _start_music(app, pet, file, form=False)
    owner = app.music.owner
    change = PackFileChange(root)
    app._release_pack_media(change)
    qtbot.waitUntil(lambda: all(barrier.is_set() for barrier in change.release_barriers))
    change.finished.set()
    assert not app.music.playing and app.music.owner is owner
    checkpoint = []
    replace_path = _pack_archive_io.durable_pack_replace

    def inspect_commit(path, destination):
        if destination == store.path:
            assert not app.music.playing
            assert player.sources.count(file.as_posix()) == 1
            checkpoint.append(True)
        return replace_path(path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(_pack_archive_io, "durable_pack_replace", inspect_commit)
        assert app._refresh_pets(notify=False)
    assert checkpoint == [True] and change not in app._pack_changes
    assert app.music.playing and app.music.owner is owner
    assert player.seek == [347] and player.sources.count(file.as_posix()) == 2


def test_release_removes_only_affected_wav_cache_entries(qapp, tmp_path, monkeypatch):
    directory = tmp_path / "changed"
    directory.mkdir()
    affected, other = directory / "changed.wav", tmp_path / "other.wav"
    affected.touch()
    other.touch()
    player = ActionAudioPlayer()
    monkeypatch.setattr(player, "_has_backend", lambda: True)
    cached, active = Mock(), Mock()
    active.isPlaying.return_value = True
    player._wav_effects = {affected: cached, other: active}
    finished = Mock()
    player.set_finished_callback(finished)
    assert player.play(other)

    player.release_pack_media(directory, lambda path: path == affected)
    cached.setSource.assert_called_once_with(QUrl())
    assert list(player._wav_effects) == [other]
    active.stop.assert_not_called()
    player.preload(affected)
    assert player.play(affected) is False and player._active_wav is active
    finished.assert_not_called()


def _write_test_wave(path):
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 1000, 0, "NONE", ""))
        stream.writeframes(b"\x00\x40" * 100)


def test_stalled_envelope_reader_keeps_pack_lease_without_blocking_shutdown(desktop, tmp_path, qtbot, monkeypatch):
    start, _, _ = desktop
    app = start(AppSettings())
    directory = app.primary_instance.catalog.manifest_path.parent.resolve()
    clip, queued_clip = directory / "stalled.wav", directory / "queued.wav"
    unrelated = tmp_path / "unrelated.wav"
    for path in (clip, queued_clip, unrelated):
        _write_test_wave(path)
    open_wave = voice_envelope.wave.open
    load = voice_envelope.load_speech_envelope
    entered, permit, handle_closed, lock_taken = (Event() for _ in range(4))
    calls = []

    class StalledRead:
        def __init__(self, stream):
            self.stream = stream

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def readframes(self, frames):
            entered.set()
            assert permit.wait(8)
            return self.stream.readframes(frames)

    @contextmanager
    def open_with_fault(path, mode):
        should_stall = Path(path) == clip
        with open_wave(path, mode) as stream:
            yield StalledRead(stream) if should_stall else stream
        if should_stall:
            handle_closed.set()

    def tracked_load(path):
        calls.append(path)
        return load(path)

    def take_pack_lock():
        with PackFileAccess.reading():
            lock_taken.set()

    monkeypatch.setattr(voice_envelope.wave, "open", open_with_fault)
    monkeypatch.setattr(voice_envelope, "load_speech_envelope", tracked_load)
    monkeypatch.setattr(voice_envelope, "_MAX_PENDING_REQUESTS", 3)
    active = voice_envelope.request_speech_envelope(clip)
    try:
        qtbot.waitUntil(entered.is_set)
        queued = voice_envelope.request_speech_envelope(queued_clip)
        duplicate = voice_envelope.request_speech_envelope(unrelated)
        live = voice_envelope.request_speech_envelope(unrelated)
        overflow = voice_envelope.request_speech_envelope(tmp_path / "overflow.wav")
        assert overflow.done() and overflow.result().continuous
        assert duplicate.cancel()

        change = PackFileChange(directory)
        app._release_pack_media(change)
        barriers = voice_envelope.release_speech_envelopes(directory)
        assert len(barriers) == 1 and barriers[0] in change.release_barriers
        assert queued.cancelled() and not live.done() and not barriers[0].is_set()

        pack_thread = Thread(target=take_pack_lock, daemon=True)
        pack_thread.start()
        qtbot.waitUntil(lock_taken.is_set, timeout=1_000)
        app.shutdown()
        assert not handle_closed.is_set() and not barriers[0].is_set() and not active.done()
    finally:
        permit.set()
    qtbot.waitUntil(lambda: active.done() and live.done())
    assert handle_closed.is_set() and barriers[0].is_set()
    assert calls == [clip, unrelated]
    assert not active.result().continuous and not live.result().continuous


def test_voice_envelope_worker_does_not_hold_python_process_open(tmp_path):
    script = """
from pathlib import Path
from threading import Event, current_thread
import sys
from shiyi_desktop_pet import voice_envelope
from shiyi_desktop_pet.hd_pack_service import PackFileAccess

path = Path(sys.argv[1]) / "stalled.wav"
path.touch()
entered = Event()
never = Event()

class NativeRead:
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def getnchannels(self):
        return 1
    def getsampwidth(self):
        return 2
    def getframerate(self):
        return 1000
    def getnframes(self):
        return 100
    def readframes(self, frames):
        assert current_thread().daemon
        entered.set()
        never.wait()

voice_envelope.wave.open = lambda *_: NativeRead()
job = voice_envelope.request_speech_envelope(path)
assert entered.wait(5)
(barrier,) = voice_envelope.release_speech_envelopes(path.parent)
assert not barrier.is_set() and not job.done()
with PackFileAccess.reading():
    print("pack lock entered while WAV read stalled", flush=True)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        timeout=8, capture_output=True, text=True, check=True,
    )
    assert result.stdout.strip() == "pack lock entered while WAV read stalled"
