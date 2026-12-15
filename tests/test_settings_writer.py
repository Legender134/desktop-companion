"""Debounced settings I/O, generation ownership and synchronous boundaries."""

from dataclasses import replace
from threading import Event, get_ident
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QObject

from shiyi_desktop_pet import settings as settings_module
from shiyi_desktop_pet import settings_writer
from shiyi_desktop_pet.settings import AppSettings, SettingsStore
from shiyi_desktop_pet.settings_writer import SettingsWriter
from test_settings_v11_and_multipet_lifecycle import desktop


@pytest.fixture
def writer(qapp, tmp_path):
    owner = QObject()
    store = SettingsStore(tmp_path / "settings.ini")
    queue = SettingsWriter(store, owner)
    yield store, queue
    queue.close()


def test_debounce_commits_detached_latest_snapshot_off_gui(desktop, qtbot, monkeypatch):
    start, store, _ = desktop
    app = start(AppSettings())
    app.primary_instance.deferred_pet_id = "missing"
    binding = str(store.path.parent / "original.png")
    initial_generation = store.save_generation
    gui = get_ident()
    started, release = Event(), Event()
    syncs, replacements = [], []
    fsync = settings_module.os.fsync
    durable_replace = settings_module._pack_archive_io.durable_pack_replace

    def sync(handle):
        syncs.append(get_ident())
        started.set()
        assert release.wait(5)
        fsync(handle)

    def commit(source, destination):
        replacements.append(get_ident())
        durable_replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(settings_module.os, "fsync", sync)
        patch.setattr(settings_module._pack_archive_io, "durable_pack_replace", commit)
        app._settings_save_timer.setInterval(1)
        app.update_instance_settings("main", scale_percent=108)
        try:
            qtbot.waitUntil(started.is_set)
            assert "scale_percent = 108" not in store.path.read_text(encoding="utf8")
            app._settings = replace(app._settings, scale_percent=125)
            app._queue_settings()
            app._settings = replace(app._settings, scale_percent=150, wallpaper_bindings={"shiyi": binding})
            app._queue_settings()
            app._settings.wallpaper_bindings["shiyi"] = "late mutation"
        finally:
            release.set()
        app._settings_writer.drain()
    assert len(replacements) == len(syncs) == 2
    assert len(set(syncs + replacements)) == 1 and gui not in syncs
    assert store.save_generation == initial_generation + 2
    saved = store.load()
    assert (saved.pet_id, saved.scale_percent) == ("missing", 150)
    assert saved.wallpaper_bindings == {"shiyi": binding}


def test_install_receipt_and_registry_publication_wait_for_write(writer):
    store, queue = writer
    store.save(AppSettings(scale_percent=121), deferred=True)
    store.pet_snapshot = None
    assert store.save_generation == 1
    store.save(AppSettings(scale_percent=140), deferred=True)
    prepared = []
    with store.committing_install("a" * 32, prepared.append):
        assert store.save_generation == 2
        previous = store.read_install_state()
        store.save(AppSettings(scale_percent=170))
    assert prepared == [previous.digest]
    assert store.read_install_state().transaction_id == "a" * 32
    assert store.load().scale_percent == 170
    queue.close()
    assert store.save_generation == 3 and not queue._thread.is_alive()


def test_failed_background_commit_preserves_concurrent_change(writer, monkeypatch):
    store, queue = writer
    store.save(AppSettings())
    external = b"[settings]\nschema_version=11\nui_theme=dark\n"
    errors = []
    queue.completed.connect(errors.append)
    monkeypatch.setattr(settings_module.os, "fsync", lambda _: store.path.write_bytes(external))
    store.save(AppSettings(scale_percent=150), deferred=True)
    queue.drain()
    assert len(errors) == 1 and isinstance(errors[0], OSError)
    assert store.save_generation == 1 and store.path.read_bytes() == external


def test_stale_failure_never_masks_a_later_success(writer, monkeypatch):
    store, queue = writer
    retired = []
    queue.completed.connect(retired.append)
    entered, release = Event(), Event()
    fsync = settings_module.os.fsync

    def fail_first(handle):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
            raise PermissionError("temporarily busy")
        fsync(handle)

    monkeypatch.setattr(settings_module.os, "fsync", fail_first)
    store.save(AppSettings(scale_percent=120), deferred=True)
    try:
        assert entered.wait(5)
        store.save(AppSettings(scale_percent=145), deferred=True)
    finally:
        release.set()
    queue.drain()
    assert retired == [None]
    assert store.save_generation == 1 and store.load().scale_percent == 145


def test_failed_worker_start_cannot_strand_shutdown_or_a_later_save(writer, monkeypatch):
    store, queue = writer
    with monkeypatch.context() as patch:
        patch.setattr(settings_writer.Thread, "start", Mock(side_effect=RuntimeError("injected start failure")))
        with pytest.raises(RuntimeError, match="injected"):
            store.save(AppSettings(), deferred=True)
        assert queue._thread is None and queue._pending is None
        queue.drain()
    store.save(AppSettings(scale_percent=145), deferred=True)
    assert store.load().scale_percent == 145
    assert store.save_generation == 1


def test_external_conflict_drops_queued_stale_write_and_surfaces_error(writer, monkeypatch):
    store, queue = writer
    store.save(AppSettings(scale_percent=100))
    retired = []
    queue.completed.connect(retired.append)
    entered, release = Event(), Event()
    fsync = settings_module.os.fsync

    def edit_during_first_fsync(handle):
        fsync(handle)
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
            external = store.path.read_text(encoding="utf-8").replace("scale_percent = 100", "scale_percent = 175")
            store.path.write_text(external, encoding="utf-8")

    monkeypatch.setattr(settings_module.os, "fsync", edit_during_first_fsync)
    store.save(AppSettings(scale_percent=120), deferred=True)
    try:
        assert entered.wait(5)
        store.save(AppSettings(scale_percent=145), deferred=True)
    finally:
        release.set()
    queue.drain()
    assert len(retired) == 1 and isinstance(retired[0], settings_module.SettingsConflictError)
    # Queued write B MUST NOT have overwritten the external edit on disk.
    assert store.load().scale_percent == 175

