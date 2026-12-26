"""Regression coverage for the Wave 1C service boundaries."""

from __future__ import annotations

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from threading import BoundedSemaphore, Event, Thread, get_ident
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock
import wave

import pytest
from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtMultimedia import QSoundEffect

from shiyi_desktop_pet import (
    ai_conversation as chat, audio_player, feedback_service as feedback,
    llm_provider as llm, music_pack, secret_store, voice_envelope, wallpaper_service, wallpaper_sync,
)
from shiyi_desktop_pet.audio_arbitration import SfxArbitrator
from shiyi_desktop_pet.music_controller import MusicController
from shiyi_desktop_pet.music_pack import MusicTrackDefinition, UserMusicLibrary
from shiyi_desktop_pet.persona import PetPersonaDefinition
from shiyi_desktop_pet.settings import AppSettings, PetOverrides
from shiyi_desktop_pet.tuning_controller import AppSettingsController
from test_music_repertoire import _FakeAudioOutput, _PlaybackSignals, signalled_music
from test_settings_writer import writer
from test_wallpaper_download import _Response, _catalog_bytes, _entry, _image_bytes
from test_wallpaper_sync import picture, sync, verified


def pytest_sessionstart(session):
    """Opt-in pytest plugin for a worktree without the ignored bundled audio files."""
    if shared := os.environ.get("DESKTOP_COMPANION_TEST_BUNDLE"):
        bundle = Path(shared)
        catalog = Path("music") / music_pack.BUILTIN_MUSIC_CATALOG_NAME
        assert (bundle / "resources" / catalog).read_bytes() == (music_pack.resource_root() / catalog).read_bytes()
        sys._MEIPASS = str(bundle)


def test_c01_preflight_and_streaming_rollback(tmp_path, monkeypatch):
    library = UserMusicLibrary(tmp_path / "library")
    a, b, bad = (tmp_path / name for name in ("a.wav", "b.ogg", "bad.txt"))
    a.write_bytes(b"a" * 700000)
    b.write_bytes(b"another")
    bad.write_bytes(b"bad")
    with pytest.raises(ValueError):
        library.import_files("pet", "form", [a, bad])
    assert not library.base_dir.exists()

    original_open = Path.open
    reads = []

    def opened(path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        if path == a:
            read = stream.read

            def bounded(size=-1):
                assert 0 < size <= 256 * 1024
                data = read(size)
                reads.append(len(data))
                return data

            stream.read = bounded
        return stream

    monkeypatch.setattr(Path, "open", opened)
    track, = library.import_files("pet", "form", [a])
    assert sum(reads) == 700000 and len(reads) >= 3
    assert track.id == "custom_" + sha256(b"a" * 700000).hexdigest()[:12]
    slot = track.file.parent
    before = set(slot.iterdir())
    index = slot / "library.json"
    old = index.read_bytes()
    real_replace = Path.replace

    def fail_publish(path, target):
        if target == index:
            raise PermissionError("index busy")
        return real_replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_publish)
    with pytest.raises(PermissionError):
        library.import_files("pet", "form", [a, b, b])
    assert set(slot.iterdir()) == before and index.read_bytes() == old
    assert library.list_tracks("pet", "form") == (track,)


def test_c01_unreadable_index_and_untracked_destination_are_preserved(tmp_path):
    library = UserMusicLibrary(tmp_path / "library")
    slot = library.base_dir / "pet" / "form"
    slot.mkdir(parents=True)
    source = tmp_path / "track.wav"
    source.write_bytes(b"audio")
    index = slot / "library.json"
    index.write_text("invalid")
    with pytest.raises(ValueError):
        library.import_files("pet", "form", [source])
    assert index.read_text() == "invalid" and list(slot.iterdir()) == [index]
    index.write_text('{"tracks":[]}')
    destination = slot / f"custom_{sha256(b'audio').hexdigest()[:12]}.wav"
    destination.write_bytes(b"existing")
    with pytest.raises(ValueError):
        library.import_files("pet", "form", [source])
    assert destination.read_bytes() == b"existing" and not list(slot.glob("*.tmp"))


def test_c01_async_import_keeps_newer_playback(qtbot, tmp_path, monkeypatch):
    library = UserMusicLibrary(tmp_path / "library")
    source = tmp_path / "a.wav"
    source.write_bytes(b"song")
    builtin = MusicTrackDefinition("existing", "Existing", source)
    player = _PlaybackSignals()
    music = MusicController(library, builtin_tracks=(builtin,), backend_factory=lambda _: (player, _FakeAudioOutput()))
    entered, release = Event(), Event()
    gui = get_ident()
    save = library.import_files
    completed = []

    def blocked(*args):
        entered.set()
        assert get_ident() != gui and release.wait(3)
        return save(*args)

    monkeypatch.setattr(library, "import_files", blocked)
    music.importFinished.connect(lambda tracks, error: completed.append((tracks, error, get_ident())))
    try:
        assert music.import_tracks_async([source])
        assert entered.wait(1)
        assert not music.import_tracks_async([source])
        assert music.play_track("existing")
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(completed))
    tracks, error, thread = completed[0]
    assert thread == gui and error is None and len(tracks) == 1
    assert music.current_track is builtin and tracks[0] in music.tracks
    music.release_media()


def test_c02_persona_snapshot_is_detached_and_persists(writer):
    store, queue = writer
    persona = PetPersonaDefinition("Pet", action_hints={"hi": "wave"})
    settings = AppSettings(ai_persona_overrides={"shiyi": persona})
    memo = {}
    assert deepcopy(persona, memo) is persona and memo[id(persona)] is persona
    queue.submit(settings)
    settings.ai_persona_overrides.clear()
    queue.drain()
    assert store.load().ai_persona_overrides == {"shiyi": persona}


def test_c03_catalog_resolves_root_once_and_checks_every_file(tmp_path, monkeypatch):
    root = tmp_path / "packs"
    pack = root / "music"
    pack.mkdir(parents=True)
    entries = [{"id": f"id{i}", "title": str(i), "file": f"{i}.wav"} for i in range(5)]
    for entry in entries:
        (pack / entry["file"]).touch()
    (pack / "music_catalog.json").write_text(json.dumps({"schemaVersion": 1, "tracks": entries}))
    real = Path.resolve
    calls = []

    def resolve(path, *args, **kwargs):
        calls.append(path)
        return tmp_path / "escaped.wav" if path.name == "4.wav" else real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    with ThreadPoolExecutor(max_workers=1) as executor:
        tracks = music_pack.load_available_music_library_async(
            executor, root, include_bundled_fallback=False, excluded_directories={tmp_path / "other"},
        ).result(timeout=2)
    assert calls.count(pack) == 1 and len(calls) == 6
    assert [t.id for t in tracks] == ["id0", "id1", "id2", "id3"]


def test_c05_cancel_closes_connecting_socket(monkeypatch):
    cancel = llm.ChatCancellation()
    transfer = llm._Transfer(cancel, monotonic() + 10, monotonic() + 5)
    cancel.transfer = transfer
    sock = Mock()
    monkeypatch.setattr(llm.socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("127.0.0.1", 1))])
    monkeypatch.setattr(llm.socket, "socket", Mock(return_value=sock))

    def connect(address):
        assert not transfer.connected.is_set()
        cancel.set()
        sock.close.assert_called_once()

    sock.connect.side_effect = connect
    with pytest.raises(llm.LLMProviderError):
        transfer.create_connection(("localhost", 1), 5, None)
    sock.connect.assert_called_once()


def test_c05_dns_deadline_prevents_late_socket(monkeypatch):
    now = [10.0]
    monkeypatch.setattr(llm, "monotonic", lambda: now[0])
    transfer = llm._Transfer(Event(), 15, 13)

    def dns(*args, **kwargs):
        now[0] = 14
        return [(2, 1, 6, "", ("127.0.0.1", 1))]

    monkeypatch.setattr(llm.socket, "getaddrinfo", dns)
    monkeypatch.setattr(llm.socket, "socket", Mock(side_effect=AssertionError("late TCP")))
    with pytest.raises(llm.LLMProviderError) as failure:
        transfer.create_connection(("localhost", 1), 5, None)
    assert failure.value.code == "connect_timeout"


def test_c05_tls_uses_tunnel_hostname_and_registers_before_handshake(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(llm, "monotonic", lambda: now[0])
    cancel = llm.ChatCancellation()
    transfer = cancel.transfer = llm._Transfer(cancel, 110, 105)
    raw, tls = Mock(), Mock()
    connection = llm.HTTPSConnection("proxy.test", 8080)
    connection.transfer = transfer
    connection._context = Mock()
    connection._context.wrap_socket.return_value = tls
    connection.set_tunnel("target.test", 443)

    def connected(conn):
        conn.sock = raw
        transfer.attach(raw, connected=False)
        now[0] += 3

    def handshake():
        assert not transfer.connected.is_set()
        cancel.set()
        tls.close.assert_called_once()

    monkeypatch.setattr(llm.HTTPConnection, "connect", connected)
    tls.do_handshake.side_effect = handshake
    connection.connect()
    connection._context.wrap_socket.assert_called_once_with(
        raw, server_hostname="target.test", do_handshake_on_connect=False,
    )
    tls.settimeout.assert_called_once_with(2.0)
    tls.do_handshake.assert_called_once()


def test_c05_cancelled_stalled_transport_releases_conversation_permit(monkeypatch, qtbot):
    entered, release = Event(), Event()
    monkeypatch.setattr(llm, "_EXIT_GRACE_SECONDS", 0.01)
    settings = AppSettings(ai_enabled=True, ai_provider_id="custom", ai_base_url="http://localhost", ai_model="test")

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(3)

    service = chat.AIConversationService(
        settings_supplier=lambda: settings,
        provider_factory=lambda p, url: llm.OpenAICompatibleProvider(p, url, SimpleNamespace(get_secret=blocked)),
        resolve_persona=lambda _: PetPersonaDefinition("Pet"), lookup_instance=lambda _: None,
    )
    service._worker_slots = BoundedSemaphore(1)
    try:
        assert service.submit("pet", "one") and entered.wait(1)
        service.cancel("pet")
        qtbot.waitUntil(lambda: service.submit("pet", "two"), timeout=1000)
        service.cancel("pet")
    finally:
        release.set()
        service.shutdown()


def test_c05_mailbox_joins_only_at_publication_and_bounds_incomplete_reply():
    mailbox = chat._StreamMailbox()
    provider = Mock()
    provider.stream.return_value = iter([llm.TextDelta("x")] * 8000 + [llm.TextDelta("extra")])
    chat._run_stream(provider, Mock(), Event(), chat.StreamingTagFilter(), mailbox.put)
    assert len(mailbox._fragments) == 8000
    assert mailbox.take() == chat._StreamUpdate("x" * 8000, "error", error_code="response_too_large")
    assert mailbox.take() is None


def test_c06_deferred_tuning_and_explicit_barrier(qapp):
    app = SimpleNamespace(
        _host_root=QObject(), _settings=AppSettings(), _shut_down=False, _settings_writer=Mock(),
        _queue_settings=Mock(), _save_settings=Mock(), _settings_save_timer=Mock(),
        _schedule_save_settings=Mock(), instance_router=SimpleNamespace(by_pet_id=lambda _: ()),
    )
    tuning = AppSettingsController(app)
    tuning._apply("pet", PetOverrides(action_weights={"wave": 2}), True)
    app._schedule_save_settings.assert_called_once()
    tuning.submit_deferred()
    tuning.reset_pet("pet")
    assert app._queue_settings.call_count == 2
    app._settings_writer.drain.assert_not_called()
    app._save_settings.assert_not_called()
    tuning.flush()
    app._save_settings.assert_called_once()


def test_c07_stopped_sfx_rechecks_source_and_token_and_releases_once(tmp_path, qtbot, monkeypatch):
    path = tmp_path / "clip.ogg"
    path.touch()
    backend = _PlaybackSignals()
    backend.setLoops = Mock()
    player = audio_player.ActionAudioPlayer()
    monkeypatch.setattr(player, "_has_backend", lambda: True)
    monkeypatch.setattr(player, "_ensure_media_player", lambda: (backend, Mock()))
    arbiter = SfxArbitrator()
    done = Mock()

    def start():
        assert arbiter.play_sfx("pet", 0, player, path, volume=1, loop=True, manual=True, on_finished=done)

    def next_turn():
        processed = Event()
        QTimer.singleShot(0, processed.set)
        qtbot.waitUntil(processed.is_set)

    start()
    backend.stop()
    assert arbiter.has_active_sfx()
    backend.play()
    next_turn()
    assert arbiter.has_active_sfx()
    backend.stop()
    backend.stop()
    qtbot.waitUntil(lambda: not arbiter.has_active_sfx())
    done.assert_called_once()
    start()
    backend.stop()
    player.stop()
    start()
    next_turn()
    assert arbiter.has_active_sfx()
    player.stop()


@pytest.mark.parametrize("reason", ["missing", "next", "catalog"])
def test_c08_lost_form_owner_notifies_once(signalled_music, reason):
    music, player, first, _, third = signalled_music
    lost, failed = [], []
    music.formOwnershipLost.connect(lambda *args: lost.append(args))
    music.formTrackFailed.connect(lambda *args: failed.append(args))
    if reason == "missing":
        music.suspend_pack_media(first.file.parent, lambda _: False)
        first.file.unlink()
        music.resume_pack_media()
    elif reason == "next":
        player.on_play = Mock(side_effect=OSError("next failed"))
        player.end()
    else:
        music.release_media()
        music.sync_context("songyu", "guzheng", None)
        assert music.current_track == third
        music.set_builtin_tracks(())
    assert music.owner is None and len(lost) == 1 and failed == lost
    assert music.is_failed_track(*lost[0])


def test_c09_preload_error_evicts_and_recovers_after_cooldown(tmp_path, monkeypatch, qapp):
    class Effect(QObject):
        statusChanged = Signal()
        Status = QSoundEffect.Status

        def __init__(self, parent):
            super().__init__(parent)
            self.status = Mock(return_value=self.Status.Loading)
            self.setSource, self.stop, self.deleteLater = Mock(), Mock(), Mock()

    path = tmp_path / "short.wav"
    path.touch()
    clock = [1.0]
    monkeypatch.setattr(audio_player, "monotonic", lambda: clock[0])
    monkeypatch.setattr(audio_player, "QSoundEffect", Effect)
    player = audio_player.ActionAudioPlayer()
    monkeypatch.setattr(player, "_has_backend", lambda: True)
    player.preload(path)
    failed = player._wav_effects[path]
    failed.status.return_value = Effect.Status.Error
    failed.statusChanged.emit()
    failed.deleteLater.assert_called_once()
    player.preload(path)
    assert path not in player._wav_effects
    clock[0] += 2
    player.preload(path)
    assert player._wav_effects[path] is not failed
    player.clear_cache()

@pytest.mark.parametrize("rate,width", [(44100, 2), (22050, 1)])
def test_c10_fractional_buckets_chunking_and_clock(rate, width, tmp_path, monkeypatch):
    path = tmp_path / "speech.wav"
    with wave.open(str(path), "wb") as output:
        output.setparams((2, width, rate, 0, "NONE", ""))
        output.writeframes((b"\x00\x40" if width == 2 else b"\xc0") * (rate * 4))
    original = wave.Wave_read.readframes
    calls = []

    def read(reader, frames):
        calls.append(frames)
        return original(reader, frames)

    monkeypatch.setattr(wave.Wave_read, "readframes", read)
    monkeypatch.setattr(voice_envelope, "_CHUNK_BYTES", 8192)
    envelope = voice_envelope.load_speech_envelope(path)
    assert len(calls) > 1 and max(calls) * width * 2 <= 8192
    assert envelope.active == (True,) * 80
    assert envelope.sample(1024, speech_start_ms=317) == (True, 707)
    assert envelope.sample(2000, speech_start_ms=317) == (False, 1683)


def test_c10_cancel_active_read_without_caching_partial_envelope(tmp_path, monkeypatch):
    path = tmp_path / "cancel.wav"
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 1, 8000, 0, "NONE", ""))
        output.writeframes(b"\xd0" * 8000)
    entered, release = Event(), Event()
    original = wave.Wave_read.readframes
    calls = []

    def read(reader, frames):
        calls.append(frames)
        entered.set()
        assert release.wait(3)
        return original(reader, frames)

    monkeypatch.setattr(wave.Wave_read, "readframes", read)
    monkeypatch.setattr(voice_envelope, "_CHUNK_BYTES", 1024)
    job = voice_envelope.request_speech_envelope(path)
    try:
        assert entered.wait(1) and job.cancel()
        barrier, = voice_envelope.release_speech_envelopes(tmp_path.resolve())
    finally:
        release.set()
    assert barrier.wait(1) and len(calls) == 1
    assert not voice_envelope.load_speech_envelope(path).continuous
    assert len(calls) > 2


def test_c11_status_only_caches_verified_metadata_and_invalidates(tmp_path, monkeypatch):
    dpapi = Mock()
    dpapi.protect.side_effect = dpapi.unprotect.side_effect = lambda data, _: data
    monkeypatch.setattr(secret_store, "_WindowsDPAPI", lambda: dpapi)
    store = secret_store.WindowsSecretStore(tmp_path)
    other = secret_store.WindowsSecretStore(tmp_path)
    first, second = "https://one.test", "https://two.test"
    try:
        assert store.secret_status("test", origin=first) == (False, False)
        other.set_secret("test", "test-key-fixture", origin=first)
        for _ in range(5):
            assert store.secret_status("test", origin=first + "/api") == (True, False)
            assert store.secret_status("test", origin=second) == (False, True)
        dpapi.unprotect.assert_called_once()
        assert "test-key-fixture" not in repr(store._status_cache)
        other.set_secret("test", "rotated-fixture", origin=second)
        assert store.secret_status("test", origin=first) == (False, True)
        assert store.get_secret("test", origin=first) is None
        next(tmp_path.iterdir()).write_bytes(b"broken")
        with pytest.raises(secret_store.SecretStoreCorruptError):
            store.secret_status("test", origin=second)
    finally:
        other.delete_secret("test")
    assert store.secret_status("test", origin=second) == (False, False)


def test_c12_background_diagnostics_redact_rotated_keys(tmp_path, monkeypatch, qtbot):
    old, new = "fixture-before-rotation", "fixture-after-rotation"
    log = tmp_path / "log"
    log.write_text(f"example {old} {new}")
    submitted = []
    entered, release = Event(), Event()
    gui = get_ident()
    threads = []
    original = feedback.collect_sanitized_log_tail

    def collect_os():
        threads.append(get_ident())
        entered.set()
        assert release.wait(3)
        return old + " " + new

    def collect_log(*args, **kwargs):
        threads.append(get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(feedback, "collect_os_info", collect_os)
    monkeypatch.setattr(feedback, "collect_sanitized_log_tail", collect_log)
    controller = feedback.FeedbackController(log_path=log, submitter=lambda _, data: submitted.append(data) or {})
    store = secret_store.SessionSecretStore()
    store.set_secret("test", old, origin="https://one.test")
    try:
        assert controller.submit(category="bug", content=f"issue {old} {new}")
        assert entered.wait(1)
        store.set_secret("test", new, origin="https://one.test")
        release.set()
        qtbot.waitUntil(lambda: not controller.snapshot.submitting)
        assert len(threads) == 2 and gui not in threads
        assert old not in str(submitted) and new not in str(submitted)
        assert "example" in submitted[0]["extra_info"]
    finally:
        release.set()
        controller.shutdown()
        store.delete_secret("test")


def test_c16_feedback_start_failure_is_recoverable(monkeypatch, qtbot):
    controller = feedback.FeedbackController(submitter=lambda *_: {"id": 12})
    with monkeypatch.context() as patch:
        patch.setattr(Thread, "start", Mock(side_effect=RuntimeError("private details")))
        assert not controller.submit(category="bug", content="issue")
        assert not controller.snapshot.submitting
        assert controller.snapshot.last_error and "private details" not in controller.snapshot.last_error
    assert controller.submit(category="bug", content="retry", include_diagnostics=False)
    qtbot.waitUntil(lambda: controller.snapshot.last_ticket_id == 12)
    controller.shutdown()


def test_c04_manual_callback_cannot_supersede_restore(sync, tmp_path):
    desktop, _, _, controller = sync
    syncer = controller()
    candidate = verified(picture(tmp_path / "manual.png"))
    first = syncer.begin_manual_intent()
    later = syncer.begin_manual_intent()
    assert later > first and not syncer.is_manual_intent_current(first)
    assert not syncer.set_manual_wallpaper(candidate.path, candidate.sha256, first)
    syncer.restore()
    restore = syncer._restore_cancelled
    assert not syncer.set_manual_wallpaper(candidate.path, candidate.sha256, later)
    assert not restore.is_set() and not desktop.writes


@pytest.fixture
def downloads(tmp_path, qapp):
    payload = _image_bytes()
    catalog = wallpaper_service.WallpaperCatalog(
        tmp_path / "catalog", server_url="https://example.test",
        opener=lambda request, **_: _Response(request.full_url, _catalog_bytes(_entry(payload))),
    )
    assert catalog.refresh()
    service = wallpaper_service.WallpaperDownloadController(catalog=catalog)
    yield service
    service.shutdown()


def test_c13_manual_preempts_auto_and_cancels_stale_queue(downloads, qtbot, tmp_path, monkeypatch):
    entered, release = Event(), Event()
    calls = []
    results = []

    def download(request, *args):
        calls.append(request)
        if request.automatic:
            entered.set()
            assert release.wait(3)
        return tmp_path / "download.png"

    monkeypatch.setattr(downloads, "_download", download)
    downloads.request_official("shiyi", None, results.append)
    try:
        assert entered.wait(1) and downloads.busy and not downloads.download_busy
        asset = downloads.catalog.by_id("spring")
        assert downloads.start_asset_download(asset)
        assert calls[0].cancel_event.is_set() and results == [None]
        cancel = downloads.request_official("shiyi", None, results.append)
        cancel()
        assert results == [None, None]
    finally:
        release.set()
    qtbot.waitUntil(lambda: not downloads.busy)
    assert [item.automatic for item in calls] == [True, False]


def test_c13_sync_invalidates_pending_official_and_skips_known_empty(sync, downloads, qtbot, monkeypatch):
    desktop, _, _, controller = sync
    syncer = controller(request_official=downloads.request_official)
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "empty", "base", 1)
    syncer._timer.stop()
    syncer._resolve()
    assert not desktop.snapshots and not syncer._pending_official
    entered, release = Event(), Event()

    def download(request, *args):
        entered.set()
        assert release.wait(3)
        return request.asset.filename

    monkeypatch.setattr(downloads, "_download", download)
    try:
        syncer.on_context_committed("owner", "shiyi", "base", 2)
        qtbot.waitUntil(entered.is_set)
        cancel = downloads._cancel_event
        syncer.on_context_committed("owner", "empty", "base", 3)
        assert cancel.is_set() and downloads._pending_official is None
    finally:
        release.set()
    qtbot.waitUntil(lambda: not downloads.busy)
    assert not desktop.writes


def test_verified_decode_reuse_still_requires_exact_digest(tmp_path, monkeypatch):
    monkeypatch.setattr(wallpaper_service, "_decoded_images", {})
    data = _image_bytes()
    path = tmp_path / "image.png"
    path.write_bytes(data)
    asset = wallpaper_service._catalog_asset(_entry(data))
    wallpaper_service._verify_image(path, asset)
    reader = wallpaper_sync.QImageReader

    def header_only(*args):
        instance = reader(*args)
        instance.read = Mock(side_effect=AssertionError("duplicate image decode"))
        return instance

    monkeypatch.setattr(wallpaper_sync, "QImageReader", header_only)
    assert wallpaper_sync._read_picture(path, for_application=True, expected_sha256=asset.sha256).data == data
    path.write_bytes(data + b"x")
    with pytest.raises(ValueError, match="digest"):
        wallpaper_sync._read_picture(path, for_application=True, expected_sha256=asset.sha256)


def test_c14_official_error_retries_only_current_context(sync, downloads, monkeypatch, qtbot):
    _, _, _, controller = sync
    monkeypatch.setattr(downloads, "_download", Mock(side_effect=OSError("offline")))
    syncer = controller(request_official=downloads.request_official)
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "shiyi", "base", 1)
    qtbot.waitUntil(lambda: syncer._retry_step == 1)
    assert syncer._timer.interval() == 30000
    syncer.on_generation_changed("owner", 2)
    assert not syncer._timer.isActive()


def test_c14_authorization_timeout_is_transient(sync, tmp_path, monkeypatch, qtbot):
    desktop, _, _, controller = sync
    candidate = picture(tmp_path / "candidate.png", 0xFF112233)
    syncer = controller(user_wallpaper=lambda *_: candidate)
    worker = syncer._worker
    monkeypatch.setattr(worker, "_check_context", lambda _: None)
    clock = iter((0, 3, 4))
    monkeypatch.setattr(wallpaper_sync, "monotonic", lambda: next(clock, 5))
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "shiyi", "base", 1)
    qtbot.waitUntil(lambda: syncer._retry_step == 1)
    assert syncer._timer.interval() == 30000 and not desktop.writes


@pytest.mark.parametrize("operation", ["failure", "cancel", "success"])
def test_c15_manual_completion_reconsiders_latest_context(sync, tmp_path, qtbot, operation):
    desktop, _, _, controller = sync
    latest = picture(tmp_path / "latest.png", 0xFF123456)
    manual = verified(picture(tmp_path / "manual.png", 0xFF778899))
    syncer = controller(user_wallpaper=lambda _, form: latest if form == "latest" else None)
    syncer.set_options(True, "owner", False)
    intent = syncer.begin_manual_intent()
    syncer.on_context_committed("owner", "pet", "old", 1)
    syncer.on_context_committed("owner", "pet", "latest", 2)
    if operation == "cancel":
        syncer.cancel_manual_intent(intent)
    else:
        digest = "0" * 64 if operation == "failure" else manual.sha256
        assert syncer.set_manual_wallpaper(manual.path, digest, intent)
    qtbot.waitUntil(lambda: bool(desktop.writes) and syncer._manual_work is None)
    expected = manual.path if operation == "success" else latest
    assert desktop.current.path.read_bytes() == expected.read_bytes()
    assert not syncer._timer.isActive()
