"""Fault injection at settings, pack-directory and native-reader boundaries."""

import ctypes
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import shutil
from threading import Event, get_ident
from time import monotonic
from uuid import uuid4
from zipfile import ZipFile

import pytest
from PySide6.QtCore import QEventLoop, QObject, QTimer

from app_support import _install_test_pet
from shiyi_desktop_pet import _pack_archive_io, modular_pack_service
from shiyi_desktop_pet._pack_archive_io import PACK_RECEIPT_NAME, PackSwapJournal, pack_content_digest, read_pack_record
from shiyi_desktop_pet.hd_pack_service import (
    HdPackEntry, PackFileAccess, PackInstallTransaction, _PACK_INSTALL_LOCK, _PENDING_PACK_INSTALLS,
    cleanup_previous_packs, download_and_install_hd_pack, read_installed_pack_sha256,
)
from shiyi_desktop_pet.instance_pack_reload import commit_reload, prepare_reload, rollback_reload
from shiyi_desktop_pet.llm_provider import CompletionFinish, TextDelta
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings, PetOverrides, SettingsStore
from shiyi_desktop_pet.update_service import DownloadCancelledError
from test_settings_v11_and_multipet_lifecycle import SECOND, _addon_zip, desktop


@pytest.mark.parametrize("operation", ["reload", "switch"])
def test_settings_failure_preserves_live_chat_and_grant(desktop, monkeypatch, qtbot, operation):
    start, store, root = desktop
    _install_test_pet(root / "pets", "otherPet", "Other")
    app = start(AppSettings(ai_enabled=True, voice_subtitles_enabled=True))
    pet = app.primary_instance
    release = Event()
    transport_entered = Event()

    class PausedProvider:
        def stream(self, _request, _cancelled):
            transport_entered.set()
            yield TextDelta("Still streaming")
            assert release.wait(5)
            yield CompletionFinish()

    monkeypatch.setattr(app.ai_conversation, "_provider_factory", lambda *_: PausedProvider())
    assert app.ai_conversation.submit(pet.pet_id, "Start a reply", instance_id=pet.instance_id)
    try:
        qtbot.waitUntil(transport_entered.is_set)
        qtbot.waitUntil(lambda: app.ai_conversation.snapshot("shiyi").partial_text == "Still streaming")
        retained_grant = pet.voice._utterance
        generation = pet.generation
        original_ini = store.path.read_bytes()
        original_context = pet.committed_context
        assert retained_grant is not None
        replace_path = _pack_archive_io.durable_pack_replace

        def fail_settings_replace(path, destination):
            if destination == store.path:
                assert pet.generation == generation
                assert pet.voice._utterance is retained_grant
                assert app.ai_conversation.snapshot("shiyi").busy
                raise PermissionError("injected settings failure")
            return replace_path(path, destination)

        with monkeypatch.context() as patch:
            patch.setattr(_pack_archive_io, "durable_pack_replace", fail_settings_replace)
            with pytest.raises(PermissionError, match="injected settings failure"):
                if operation == "reload":
                    app._refresh_pets(notify=False)
                else:
                    pet._switch_pet("otherPet")
        assert pet.pet_id == "shiyi" and pet.generation == generation
        assert pet.voice._utterance is retained_grant and pet.committed_context == original_context
        assert store.path.read_bytes() == original_ini
        assert app.ai_conversation.snapshot("shiyi").busy
    finally:
        release.set()
    qtbot.waitUntil(lambda: not app.ai_conversation.snapshot("shiyi").busy)
    assert app.ai_conversation.snapshot("shiyi").messages[-1].content == "Still streaming"


@pytest.mark.parametrize("hidden", [False, True])
def test_reloaded_context_waits_for_the_new_generations_pixels(desktop, qtbot, hidden):
    start, _, _ = desktop
    app = start(AppSettings(gaze_enabled=False, wander_enabled=False))
    pet = app.primary_instance
    qtbot.waitUntil(lambda: pet.committed_context is not None)
    previous = pet.committed_context
    published = []
    pet.contextCommitted.connect(
        lambda _id, *context: published.append((context, pet.window.frame_presented))
    )
    if hidden:
        pet.window.hide()
    assert app._refresh_pets(notify=False)
    expected = (pet.pet_id, pet.stable_form_id, previous[2] + 1)
    if hidden:
        assert not published and pet.committed_context == previous
        pet.window.show()
    qtbot.waitUntil(lambda: pet.committed_context == expected)
    assert published == [(expected, True)]


@pytest.mark.parametrize("superseded", [False, True])
def test_failed_hidden_reload_publishes_after_show_hide_show(desktop, qtbot, monkeypatch, superseded):
    start, _, root = desktop
    _install_test_pet(root / "pets", "otherPet", "Other")
    app = start(AppSettings())
    pet = app.primary_instance
    qtbot.waitUntil(lambda: pet.committed_context is not None)
    previous = pet.committed_context
    contexts = []
    pet.contextCommitted.connect(
        lambda _id, *context: contexts.append((context, pet.window.frame_presented))
    )

    def fail_restart(*_):
        raise OSError("injected restart failure")

    window = pet.window
    window.hide()
    with monkeypatch.context() as patch:
        patch.setattr(pet, "_resume_reload", fail_restart)
        pet._switch_pet("otherPet")
    assert pet.pet_id == "otherPet"
    assert pet.generation == previous[2] + 1
    assert window.current_frame is pet._paused_idle_frame
    assert not pet.animation_timer.isActive()

    window.show()
    assert not window.frame_presented
    window.hide()
    assert not contexts and pet.committed_context == previous
    assert not app._wallpaper_context_is_current(pet.instance_id, *previous)
    if superseded:
        pet._switch_pet("shiyi")
        assert pet.generation == previous[2] + 2
        assert pet._paused_idle_frame is None
    expected = (pet.pet_id, pet.stable_form_id, pet.generation)
    assert not app._wallpaper_context_is_current(pet.instance_id, *expected)
    assert not contexts

    window.show()
    qtbot.waitUntil(lambda: pet.committed_context == expected)
    assert contexts == [(expected, True)]
    assert app._wallpaper_context_is_current(pet.instance_id, *expected)

    window.hide()
    window.show()
    qtbot.waitUntil(lambda: window.frame_presented)
    assert contexts == [(expected, True)]


@pytest.mark.parametrize("operation", ["reload", "switch"])
def test_restart_failure_keeps_the_committed_idle_and_allows_retry(desktop, monkeypatch, operation):
    start, store, root = desktop
    _install_test_pet(root / "pets", "otherPet", "Other")
    app = start(AppSettings())
    pet = app.primary_instance
    generation = pet.generation
    expected_pet = "otherPet" if operation == "switch" else "shiyi"
    restart_state = []

    def fail_restart(*_):
        # Both durable settings and callback generations have crossed the
        # commit boundary by the time anything can restart playback.
        restart_state.append((store.load().pet_id, pet.generation))
        raise OSError("injected restart failure")

    with monkeypatch.context() as patch:
        patch.setattr(pet, "_resume_reload", fail_restart)
        if operation == "switch":
            pet._switch_pet("otherPet")
        else:
            assert app._refresh_pets(notify=False)
    assert pet.catalog.pet_id == expected_pet == app.settings.pet_id
    assert restart_state == [(expected_pet, generation + 1)]
    assert pet.window.current_frame is pet._paused_idle_frame
    assert pet.committed_context == (expected_pet, pet.stable_form_id, generation + 1)
    assert not pet.animation_timer.isActive()
    assert any("播放已暂停" in message for _, message, _ in app.tray.messages)
    pet._switch_pet(expected_pet, force=True)
    assert pet._paused_idle_frame is None and pet.animation_timer.isActive()


def test_render_publication_failure_preserves_durable_settings_and_pauses_idle(desktop, monkeypatch):
    start, store, root = desktop
    _install_test_pet(root / "pets", "otherPet", "Other")
    app = start(AppSettings())
    pet = app.primary_instance
    generation = pet.generation
    plan = prepare_reload(app._pet_snapshot, (pet.instance_id,), host=app, replacement_id="otherPet")

    def fail_publication():
        raise OSError("injected render publication failure")

    monkeypatch.setattr(plan, "publish_resources", fail_publication)
    try:
        commit_reload(plan)
    finally:
        rollback_reload(plan)
    assert pet.pet_id == app.settings.pet_id == store.load().pet_id == "otherPet"
    assert pet.generation == generation + 1
    assert pet._paused_idle_frame is pet.window.current_frame
    assert not pet.animation_timer.isActive()


def _swap(target, staged, file_access=None, change=None):
    digest, size = pack_content_digest(staged)
    with _PACK_INSTALL_LOCK:
        return PackInstallTransaction.swap(target, staged, {
            "sha256": "a" * 64,
            "size_bytes": 123,
            "installed_size_bytes": size,
        }, file_access, change, content_sha256=digest)


def _simulate_exit(transaction):
    with _PACK_INSTALL_LOCK:
        _PENDING_PACK_INSTALLS.discard(transaction.directory)


def test_install_verifiers_wait_for_running_callback_across_nested_qt_loop(qapp):
    owner = QObject()
    access = PackFileAccess(owner)
    first, second, cancelled = Future(), Future(), Future()
    events = []

    def verify_first():
        events.append("first entered")
        loop = QEventLoop()

        def receive_waiting_verifiers():
            access._verify.emit(lambda: events.append("second entered"), second)
            access._verify.emit(lambda: events.append("cancelled entered"), cancelled)
            cancelled.cancel()
            events.append("Qt event delivered")
            loop.quit()

        QTimer.singleShot(0, receive_waiting_verifiers)
        loop.exec()
        events.append("first exited")
        raise OSError("injected verifier failure")

    access._verify.emit(verify_first, first)
    assert events == ["first entered", "Qt event delivered", "first exited", "second entered"]
    assert isinstance(first.exception(timeout=0), OSError)
    assert second.result(timeout=0) is None
    assert cancelled.cancelled()


def test_concurrent_pack_install_retries_scan_revoked_by_another_handoff(desktop, tmp_path, monkeypatch, qtbot):
    start, store, root = desktop
    first_target = root / "pets" / "firstPet"
    first_stage = _install_test_pet(tmp_path / "staging", "firstPet", "First candidate")
    second_target = root / "pets" / "secondPet"
    second_stage = _install_test_pet(tmp_path / "staging", "secondPet", "Second candidate")
    app = start(AppSettings())
    access = app._voice_files
    cancel = Event()
    scanning_first = Event()
    second_handoff = Event()
    commit_order = []
    first_scans = []
    scan = app._scan_pets

    def notify_handoff(change):
        if change.directory == second_target:
            second_handoff.set()

    def scan_during_handoff(pet_id, **kwargs):
        if pet_id == "firstPet":
            first_scans.append(pet_id)
            if len(first_scans) == 1:
                scanning_first.set()
                assert second_handoff.wait(5)
        return scan(pet_id, **kwargs)

    def install(target, stage):
        if target == second_target:
            assert scanning_first.wait(5)
        with access.changing(target, cancel, installing_pet=target.name) as change:
            transaction = _swap(target, stage, access, change)
        access.verify_install(
            transaction, lambda: app._verify_pack_install(app.pet_store, target.name, "standard", transaction),
            cancel, lambda: commit_order.append(target.name),
        )
        return transaction

    access.releaseRequested.connect(notify_handoff)
    monkeypatch.setattr(app, "_scan_pets", scan_during_handoff)
    with ThreadPoolExecutor(max_workers=2) as downloads:
        installs = (downloads.submit(install, first_target, first_stage),
                    downloads.submit(install, second_target, second_stage))
        try:
            qtbot.waitUntil(lambda: all(task.done() for task in installs), timeout=9000)
        finally:
            cancel.set()
    transactions = [task.result() for task in installs]
    assert len(first_scans) >= 2
    assert commit_order == ["firstPet", "secondPet"]
    assert all(transaction.committed for transaction in transactions)
    assert store.read_install_state().transaction_id == transactions[1].transaction_id
    assert app.pet_registry.snapshot.by_id("firstPet").display_name == "First candidate"
    assert app.pet_registry.snapshot.by_id("secondPet").display_name == "Second candidate"


def test_hd_and_addon_for_same_pet_serialize_handoff_through_activation(desktop, tmp_path, monkeypatch, qtbot):
    start, store, root = desktop
    staged = _install_test_pet(tmp_path / "download", "shiyi", "HD candidate")
    archive = BytesIO()
    with ZipFile(archive, "w") as packaged:
        for path in staged.iterdir():
            packaged.write(path, f"{staged.name}/{path.name}")
    hd_payload = archive.getvalue()
    addon_payload = _addon_zip(42)

    hd = HdPackEntry(
        "shiyi", "HD candidate", download_url="https://example.test/shiyi-hd.zip",
        size_bytes=len(hd_payload), sha256=sha256(hd_payload).hexdigest(),
    )
    addon = modular_pack_service.AddonPackEntry(
        pet_id="shiyi", addon_id="wide-spells", display_name="Wide spells", category="wide-spells",
        version="1.0.0", description="Test overlay", filename="wide-spells.zip",
        download_url="https://example.test/wide-spells.zip", size_bytes=len(addon_payload),
        sha256=sha256(addon_payload).hexdigest(),
    )
    app = start(AppSettings())
    access = app._voice_files
    addon_target = root / "addon-packs" / "shiyi" / "wide-spells"
    cancel = Event()
    scanning_hd = Event()
    competing_for_handoff = Event()
    order = []
    scan = app._scan_pets
    wait = access._install_condition.wait

    def wait_for_install_turn(timeout):
        competing_for_handoff.set()
        return wait(timeout)

    def scan_with_addon_waiting(*args, **kwargs):
        if not scanning_hd.is_set():
            scanning_hd.set()
            assert competing_for_handoff.wait(5)
        return scan(*args, **kwargs)

    def note_handoff(change):
        if change.directory == addon_target:
            order.append("addon handoff")
            competing_for_handoff.set()

    def install_hd():
        transaction = download_and_install_hd_pack(
            hd, root / "hd-packs", opener=lambda *_, **__: BytesIO(hd_payload),
            file_access=access, cancel_event=cancel, defer_commit=True,
        )
        access.verify_install(
            transaction, lambda: app._verify_pack_install(app.hd_packs, "shiyi", "hd", transaction),
            cancel, lambda: order.append("HD committed"),
        )
        return transaction

    def install_addon():
        assert scanning_hd.wait(5)
        transaction = modular_pack_service.download_and_install_addon_pack(
            addon, root / "addon-packs", file_access=access, cancel_event=cancel, defer_commit=True,
        )
        access.verify_install(
            transaction, lambda: app._verify_addon_install("shiyi", addon.addon_id, transaction),
            cancel, lambda: order.append("addon committed"),
        )
        return transaction

    monkeypatch.setattr(access._install_condition, "wait", wait_for_install_turn)
    monkeypatch.setattr(modular_pack_service, "urlopen", lambda *_, **__: BytesIO(addon_payload))
    monkeypatch.setattr(app, "_scan_pets", scan_with_addon_waiting)
    access.releaseRequested.connect(note_handoff)
    with ThreadPoolExecutor(max_workers=2) as downloads:
        tasks = (downloads.submit(install_hd), downloads.submit(install_addon))
        try:
            qtbot.waitUntil(lambda: all(task.done() for task in tasks), timeout=12000)
        finally:
            cancel.set()
    hd_install, addon_install = (task.result() for task in tasks)
    assert order == ["HD committed", "addon handoff", "addon committed"]
    assert store.read_install_state().transaction_id == addon_install.transaction_id
    assert store.load().hd_pack_pets == {"shiyi"}
    assert read_installed_pack_sha256(hd_install.directory) == hd.sha256
    assert read_installed_pack_sha256(addon_target) == addon.sha256
    assert app.catalog.pack_tier == "hd"
    assert app.catalog.definition("cosmicUltimate").spec.frame_ms == 42


def test_hd_install_ignores_unfinished_addon_with_the_same_leaf_id(desktop, tmp_path):
    start, store, root = desktop
    _install_test_pet(root / "pets", "songyu", "Songyu")
    staged = _install_test_pet(tmp_path / "download", "shiyi", "HD candidate")
    archive = BytesIO()
    with ZipFile(archive, "w") as packaged:
        for path in staged.iterdir():
            packaged.write(path, f"{staged.name}/{path.name}")
    payload = archive.getvalue()
    hd = HdPackEntry(
        "shiyi", "HD candidate", download_url="https://example.test/shiyi-hd.zip",
        size_bytes=len(payload), sha256=sha256(payload).hexdigest(),
    )
    app = start(AppSettings())
    access = app._voice_files
    cancel = Event()
    addon_target = root / "addon-packs" / "songyu" / "shiyi"

    with access.changing(addon_target, cancel, installing_pet="songyu") as addon_change:
        try:
            transaction = download_and_install_hd_pack(
                hd, root / "hd-packs", opener=lambda *_, **__: BytesIO(payload),
                file_access=access, cancel_event=cancel, defer_commit=True,
            )
            access.verify_install(
                transaction, lambda: app._verify_pack_install(app.hd_packs, "shiyi", "hd", transaction),
                cancel, lambda: None,
            )
            assert addon_change in app._pack_changes and not addon_change.finished.is_set()
            assert transaction.committed
            assert read_installed_pack_sha256(root / "hd-packs" / "shiyi") == hd.sha256
            assert store.read_install_state().transaction_id == transaction.transaction_id
            assert store.load().hd_pack_pets == {"shiyi"}
            assert app.catalog.pack_tier == "hd"
        finally:
            app._restore_pack_changes({addon_change})


def test_cancelled_waiter_and_failed_swap_leave_install_turn_available(qtbot, tmp_path, monkeypatch):
    owner = QObject()
    access = PackFileAccess(owner)
    waiting = Event()
    cancel = Event()
    retry_cancel = Event()
    handoffs = []
    wait = access._install_condition.wait

    def wait_for_install_turn(timeout):
        waiting.set()
        return wait(timeout)

    def change_addon(cancellation):
        with access.changing(tmp_path / "addon", cancellation, installing_pet="SHIYI"):
            pass

    monkeypatch.setattr(access._install_condition, "wait", wait_for_install_turn)
    access.releaseRequested.connect(lambda change: handoffs.append(change.directory.name))
    with ThreadPoolExecutor(max_workers=1) as downloads:
        with pytest.raises(PermissionError, match="swap failed"):
            with access.changing(tmp_path / "hd", Event(), installing_pet="shiyi"):
                blocked = downloads.submit(change_addon, cancel)
                try:
                    assert waiting.wait(2)
                finally:
                    cancel.set()
                with pytest.raises(DownloadCancelledError):
                    blocked.result(timeout=2)
                raise PermissionError("swap failed")

        retry = downloads.submit(change_addon, retry_cancel)
        try:
            qtbot.waitUntil(retry.done)
        finally:
            retry_cancel.set()
        retry.result()
    assert handoffs == ["hd", "addon"]


@pytest.mark.parametrize("phase_call", [1, 2, 3], ids=["scan", "opening", "validation"])
def test_pack_install_retries_when_another_pet_persists_an_automatic_form(
    desktop, tmp_path, monkeypatch, qtbot, phase_call,
):
    start, store, root = desktop
    target = _install_test_pet(root / "pets", "journalPet", "Previous")
    staged = _install_test_pet(tmp_path / "staging", "journalPet", "Candidate")
    staged_identity = staged.stat()
    shutil.copytree(resource_root() / "pets" / "songyu", root / "pets" / "songyu")
    app = start(AppSettings(
        pet_id="journalPet", form_switch_mode="instant",
        pet_overrides={"songyu": PetOverrides(form_weights={"default": 0, "bell": 100, "guzheng": 0})},
    ))
    sibling = app.spawn_pet("songyu", instance_id=SECOND, focus=False)
    app.dispatch_menu(MenuCommand("toggle", True, "auto_form_switch_enabled"))
    # Keep the sibling's opening surface ready so it can present while the
    # candidate worker is waiting for the GUI event below.
    app.dispatch_menu(MenuCommand("form", "bell", instance_id=SECOND))
    qtbot.waitUntil(lambda: app.settings.instances[SECOND].form_id == "bell")
    app.dispatch_menu(MenuCommand("form", "default", instance_id=SECOND))
    qtbot.waitUntil(lambda: app.settings.instances[SECOND].form_id == "default")
    app._flush_settings()

    transaction = _swap(target, staged, app._voice_files)
    attempt_calls = []
    form_saved = []
    preparation = app._prepare_pack_media

    def await_during_form_change(directories, work, **kwargs):
        attempt_calls.append(directories)
        if len(attempt_calls) != phase_call:
            return preparation(directories, work, **kwargs)
        release = Event()

        def change_form():
            try:
                deadline = sibling.multiform.idle_exit_deadline_ms
                assert deadline is not None and sibling._try_due_form_switch(deadline)
                assert sibling.stable_form_id == "bell"
                sibling.window.repaint()
                app._flush_settings()
                form_saved.append(store.load().instances[SECOND].form_id)
            finally:
                release.set()

        def gated_work():
            assert release.wait(5)
            return work()

        QTimer.singleShot(0, change_form)
        return preparation(directories, gated_work, **kwargs)

    monkeypatch.setattr(app, "_prepare_pack_media", await_during_form_change)
    try:
        sibling_generation = sibling.generation
        app._verify_pack_install(app.pet_store, "journalPet", "standard", transaction)
        assert form_saved == ["bell"]
        assert attempt_calls.count(attempt_calls[0]) == 2
        assert transaction.committed and os.path.samestat(staged_identity, target.stat())
        assert store.read_install_state().transaction_id == transaction.transaction_id
        assert app.primary_instance.catalog.display_name == "Candidate"
        assert sibling.generation == sibling_generation
        assert app.settings.instances[SECOND].form_id == store.load().instances[SECOND].form_id == "bell"
    finally:
        transaction.rollback()


@pytest.mark.skipif(os.name != "nt", reason="requires the Windows native rename API")
def test_transaction_renames_use_native_write_through_without_copy(tmp_path, monkeypatch):
    root = tmp_path / "pets"
    target = _install_test_pet(root, "journalPet", "Previous")
    staged = _install_test_pet(tmp_path / "staging", "journalPet", "Candidate")
    store = SettingsStore(tmp_path / "settings.ini")
    store.save(AppSettings())
    staged_identity, previous_identity = staged.stat(), target.stat()
    calls = []
    move_file = _pack_archive_io._move_file_ex

    def observe(source, destination, flags):
        old_path, new_path = Path(source), Path(destination)
        assert old_path.stat().st_dev == new_path.parent.stat().st_dev
        calls.append((old_path, new_path, flags))
        return move_file(source, destination, flags)

    monkeypatch.setattr(_pack_archive_io, "_move_file_ex", observe)
    transaction = _swap(target, staged)
    try:
        with store.committing_install(transaction.transaction_id, transaction.prepare_commit):
            store.save(replace(AppSettings(), pet_id="journalPet"))
        journal = transaction._journal
        assert all(flags == 0x9 for _, _, flags in calls)
        assert [destination for _, destination, _ in calls] == [
            journal.path, journal.backup, target, journal.path, target / PACK_RECEIPT_NAME, store.path,
        ]
        assert os.path.samestat(staged_identity, target.stat())
        assert os.path.samestat(previous_identity, journal.backup.stat())
        assert store.load().pet_id == "journalPet"
        assert store.read_install_state().transaction_id == transaction.transaction_id
    finally:
        _simulate_exit(transaction)
    assert not cleanup_previous_packs(root, settings=store.read_install_state())
    assert not journal.backup.exists()


@pytest.mark.skipif(os.name != "nt", reason="requires the Windows native rename API")
def test_cross_volume_rename_failure_never_falls_back_to_copy(tmp_path, monkeypatch):
    source, destination = tmp_path / "temporary", tmp_path / "committed"
    source.write_bytes(b"candidate")
    destination.write_bytes(b"previous")

    def cross_volume(_source, _destination, flags):
        assert flags == 0x9
        ctypes.set_last_error(17)  # ERROR_NOT_SAME_DEVICE
        return 0

    monkeypatch.setattr(_pack_archive_io, "_move_file_ex", cross_volume)
    with pytest.raises(OSError) as failure:
        _pack_archive_io.durable_pack_replace(source, destination)
    assert failure.value.winerror == 17
    assert source.read_bytes() == b"candidate" and destination.read_bytes() == b"previous"


@pytest.mark.parametrize("crash_point", [
    "before_receipt", "after_receipt", "after_settings", "ambiguous_settings", "missing_settings", "bad_receipt",
    "same_stamp_edit",
])
def test_startup_journal_reconciles_receipt_backup_and_atomic_ini(tmp_path, monkeypatch, crash_point):
    root = tmp_path / "pets"
    target = _install_test_pet(root, "journalPet", "Previous")
    staged = _install_test_pet(tmp_path / "staging", "journalPet", "Candidate")
    (staged / "payload.bin").write_bytes(b"before")
    old_manifest = (target / "pet.json").read_bytes()
    old_identity, staged_identity = target.stat(), staged.stat()
    store = SettingsStore(tmp_path / "settings.ini")
    store.save(AppSettings())
    old_ini = store.path.read_bytes()
    transaction = _swap(target, staged)
    journal = transaction._journal
    assert journal.transaction_id in journal.backup.name
    assert os.path.samestat(old_identity, journal.backup.stat())
    assert os.path.samestat(staged_identity, target.stat())

    if crash_point != "before_receipt":
        if crash_point in {"after_receipt", "ambiguous_settings", "missing_settings"}:
            replace_path = _pack_archive_io.durable_pack_replace

            def fail_after_receipt(path, destination):
                if destination == store.path:
                    assert (journal.backup / "pet.json").read_bytes() == old_manifest
                    assert read_pack_record(target / PACK_RECEIPT_NAME)["transaction_id"] == transaction.transaction_id
                    raise OSError("power loss before settings replacement")
                return replace_path(path, destination)

            with monkeypatch.context() as patch:
                patch.setattr(_pack_archive_io, "durable_pack_replace", fail_after_receipt)
                with pytest.raises(OSError, match="power loss"):
                    with store.committing_install(transaction.transaction_id, transaction.prepare_commit):
                        store.save(replace(AppSettings(), pet_id="journalPet"))
            assert store.path.read_bytes() == old_ini
            if crash_point == "ambiguous_settings":
                store.path.write_bytes(b"[damaged settings")
            elif crash_point == "missing_settings":
                store.path.unlink()
        else:
            with store.committing_install(transaction.transaction_id, transaction.prepare_commit):
                store.save(replace(AppSettings(), pet_id="journalPet"))
            assert store.read_install_state().transaction_id == journal.transaction_id
            assert not transaction.rollback()
            if crash_point == "bad_receipt":
                (target / PACK_RECEIPT_NAME).write_text("{}", encoding="utf-8")
            elif crash_point == "same_stamp_edit":
                _replace_payload_and_restore_mtime(target / "payload.bin")
    _simulate_exit(transaction)

    blocked = cleanup_previous_packs(root, settings=store.read_install_state())
    if crash_point in {"ambiguous_settings", "missing_settings", "bad_receipt", "same_stamp_edit"}:
        assert blocked == {target}
        assert (journal.backup / "pet.json").read_bytes() == old_manifest
        assert journal.path.is_file()
    else:
        assert blocked == frozenset()
        assert not journal.path.exists() and not journal.backup.exists()
        if crash_point == "after_settings":
            assert "Candidate" in (target / "pet.json").read_text(encoding="utf-8")
            assert read_pack_record(target / PACK_RECEIPT_NAME)["transaction_id"] == store.read_install_state().transaction_id
        else:
            assert (target / "pet.json").read_bytes() == old_manifest
            assert not (target / PACK_RECEIPT_NAME).exists()


def _replace_payload_and_restore_mtime(path):
    before = path.stat()
    path.write_bytes(b"edited")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert before.st_mtime_ns == after.st_mtime_ns and before.st_size == after.st_size


def test_live_retirement_seals_candidate_bytes_off_gui_and_preserves_backup(desktop, tmp_path, monkeypatch, qtbot):
    start, store, root = desktop
    target = _install_test_pet(root / "pets", "journalPet", "Previous")
    staged = _install_test_pet(tmp_path / "staging", "journalPet", "Candidate")
    (staged / "payload.bin").write_bytes(b"before")
    app = start(AppSettings(pet_id="journalPet"))
    transaction = _swap(target, staged, app._voice_files)
    journal = transaction._journal
    _replace_payload_and_restore_mtime(target / "payload.bin")
    gui_thread = get_ident()
    checks = []

    def verify_contents(directory):
        checks.append((get_ident(), _PACK_INSTALL_LOCK._is_owned()))
        return pack_content_digest(directory)

    monkeypatch.setattr(_pack_archive_io, "pack_content_digest", verify_contents)
    try:
        app._verify_pack_install(app.pet_store, "journalPet", "standard", transaction)
        assert transaction.committed
        qtbot.waitUntil(lambda: target in app._pack_recovery_pending)
        assert len(checks) == 1 and checks[0][0] != gui_thread and checks[0][1] is False
        assert app._pack_media_blocked(target / "pet.json")
        assert read_pack_record(target / PACK_RECEIPT_NAME)["transaction_id"] == store.read_install_state().transaction_id
        assert journal.path.exists() and journal.backup.is_dir()
    finally:
        transaction.rollback()


def test_conflicting_journals_are_rejected_before_any_backup_retirement(tmp_path):
    root = tmp_path / "pets"
    target = _install_test_pet(root, "journalPet", "Previous")
    staged = _install_test_pet(tmp_path / "staging", "journalPet", "Candidate")
    store = SettingsStore(tmp_path / "settings.ini")
    store.save(AppSettings())
    transaction = _swap(target, staged)
    with store.committing_install(transaction.transaction_id, transaction.prepare_commit):
        store.save(AppSettings())
    journal = transaction._journal
    competing_id = uuid4().hex
    duplicate = replace(journal, transaction_id=competing_id, receipt={**journal.receipt, "transaction_id": competing_id})
    duplicate.write()
    _simulate_exit(transaction)
    assert cleanup_previous_packs(root, settings=store.read_install_state()) == {target}
    assert journal.path.exists() and duplicate.path.exists() and journal.backup.is_dir()
    assert "Candidate" in (target / "pet.json").read_text(encoding="utf-8")


@pytest.mark.parametrize("fault", ["after_replace", "after_save"])
def test_post_save_exception_does_not_undo_runtime_or_install_commit(desktop, tmp_path, monkeypatch, fault):
    start, store, root = desktop
    target = _install_test_pet(root / "pets", "journalPet", "Previous")
    staged = _install_test_pet(tmp_path / "staging", "journalPet", "Candidate")
    app = start(AppSettings(pet_id="journalPet"))
    transaction = _swap(target, staged)
    generation = app.primary_instance.generation
    replace_path = _pack_archive_io.durable_pack_replace
    save_settings = store.save

    def fail_after_replace(path, destination):
        result = replace_path(path, destination)
        if destination == store.path:
            raise OSError("injected failure after rename")
        return result

    def fail_after_save(settings):
        save_settings(settings)
        raise OSError("injected failure after settings save")

    try:
        with monkeypatch.context() as patch:
            if fault == "after_replace":
                patch.setattr(_pack_archive_io, "durable_pack_replace", fail_after_replace)
            else:
                patch.setattr(store, "save", fail_after_save)
            app._verify_pack_install(app.pet_store, "journalPet", "standard", transaction)
        assert transaction.committed
        assert app.primary_instance.catalog.display_name == "Candidate"
        assert app.primary_instance.generation == generation + 1
        assert store.read_install_state().transaction_id == transaction.transaction_id
    finally:
        transaction.rollback()


def test_startup_recovers_crash_after_only_the_backup_rename(desktop, tmp_path):
    start, _, root = desktop
    target = _install_test_pet(root / "pets", "journalPet", "Original")
    staged = _install_test_pet(tmp_path / "staging", "journalPet", "Candidate")
    digest, size = pack_content_digest(staged)
    journal = PackSwapJournal.begin(target, staged, {
        "sha256": "a" * 64, "size_bytes": 123, "installed_size_bytes": size,
    }, digest)
    _pack_archive_io.durable_pack_replace(target, journal.backup)
    assert not target.exists()

    app = start(AppSettings(pet_id="journalPet"))
    assert app.primary_instance.catalog.display_name == "Original"
    assert not journal.path.exists() and not journal.backup.exists()


@pytest.mark.parametrize("phase", ["pending", "retiring"])
def test_startup_uses_proven_legacy_successor_without_retiring_old_pack(desktop, tmp_path, phase):
    start, store, root = desktop
    target = _install_test_pet(root / "pets", "journalPet", "Previous")
    (target / "private").write_bytes(b"keep me")
    staged = _install_test_pet(tmp_path / "staging", "journalPet", "Verified")
    transaction = _swap(target, staged)
    with store.committing_install(transaction.transaction_id, transaction.prepare_commit):
        store.save(AppSettings(pet_id="journalPet"))
    _simulate_exit(transaction)
    journal = transaction._journal
    legacy = _pack_archive_io.read_pack_record(journal.path)
    for name in ("predecessor_proof", "rejected_phase", "rejected_proof"):
        legacy.pop(name, None)
    legacy.update(version=1, phase=phase)
    _pack_archive_io.write_pack_record(journal.path, legacy)
    previous = journal.backup
    if phase == "retiring":
        previous = journal.retirement
        journal.backup.rename(previous)

    app = start()
    assert target not in app._pack_recovery_pending
    assert app.primary_instance.pet_id == "journalPet"
    assert app.primary_instance.catalog.display_name == "Verified"
    assert _pack_archive_io.read_pack_record(journal.path) == legacy
    assert (previous / "private").read_bytes() == b"keep me"


def test_unresolved_startup_candidate_keeps_the_saved_pet_selection(desktop, tmp_path):
    start, store, root = desktop
    target = _install_test_pet(root / "pets", "journalPet", "Original")
    staged = _install_test_pet(tmp_path / "staging", "journalPet", "Pending")
    settings = AppSettings(pet_id="journalPet")
    store.save(settings)
    transaction = _swap(target, staged)
    transaction.prepare_commit(store.read_install_state().digest)
    store.save(replace(settings, gaze_enabled=not settings.gaze_enabled))
    _simulate_exit(transaction)

    app = start()
    assert app.primary_instance.pet_id == "shiyi"
    assert app.primary_instance.deferred_pet_id == "journalPet"
    assert target in app._pack_recovery_pending and transaction._journal.backup.is_dir()
    app.shutdown()
    assert store.load().pet_id == "journalPet"


def test_refresh_narrows_reopened_tier_without_reopening_journaled_candidate(desktop, tmp_path, monkeypatch):
    start, store, root = desktop
    tier = root / "pets"
    target = _install_test_pet(tier, "journalPet", "Original")
    staged = _install_test_pet(tmp_path / "staging", "journalPet", "Uncommitted")
    _install_test_pet(tier, "usablePet", "Healthy")
    settings = AppSettings(pet_id="journalPet")
    store.save(settings)
    transaction = _swap(target, staged)
    transaction.prepare_commit(store.read_install_state().digest)
    _simulate_exit(transaction)
    journal = transaction._journal
    old_journal = journal.path.read_bytes()
    old_backup = (journal.backup / "pet.json").read_bytes()
    old_receipt = (target / PACK_RECEIPT_NAME).read_bytes()
    iterdir = Path.iterdir

    def unavailable(path):
        if path == tier:
            raise PermissionError("tier temporarily unavailable")
        return iterdir(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "iterdir", unavailable)
        app = start()
    assert app.primary_instance.pet_id == "shiyi"
    assert tier in app._pack_recovery_pending

    with monkeypatch.context() as patch:
        patch.setattr(_pack_archive_io, "read_pack_record", lambda *_: pytest.fail("refresh opened a journal or receipt"))
        patch.setattr(_pack_archive_io, "pack_content_digest", lambda *_: pytest.fail("refresh hashed package content"))
        assert not app._refresh_pets(notify=True)
    assert app._pack_recovery_pending == {target}
    assert app.primary_instance.pet_id == "shiyi" and app.primary_instance.deferred_pet_id == "journalPet"
    assert app._scan_pets("usablePet")[1].pet_id == "usablePet"
    assert journal.path.read_bytes() == old_journal
    assert (journal.backup / "pet.json").read_bytes() == old_backup
    assert (target / PACK_RECEIPT_NAME).read_bytes() == old_receipt


def test_refresh_inventory_handles_nested_addon_namespaces_and_fails_closed(tmp_path, monkeypatch):
    root = tmp_path / "addon-packs"
    pet_root = root / "journalPet"
    pet_root.mkdir(parents=True)
    target = pet_root / "wide-spells"
    target.mkdir()
    (pet_root / f".install-{target.name}-{uuid4().hex}.json").write_text("{", encoding="utf-8")
    unreadable = root / "unreadablePet"
    unreadable.mkdir()
    path_info = _pack_archive_io.path_info

    def reject_reparse(path):
        if path == unreadable:
            raise ValueError("directory is a reparse point")
        return path_info(path)

    monkeypatch.setattr(_pack_archive_io, "path_info", reject_reparse)
    assert _pack_archive_io.inspect_pack_recovery_artifacts(root, child_namespace=str.isalnum) == {target, unreadable}
    (root / ".install-unknown-transaction.json").touch()
    assert _pack_archive_io.inspect_pack_recovery_artifacts(root, child_namespace=str.isalnum) == {root}


def test_replacement_failure_drains_asynchronously_before_rollback(desktop, tmp_path, monkeypatch, qtbot):
    start, _, root = desktop
    target = _install_test_pet(root / "pets", "journalPet", "Original")
    staged = _install_test_pet(tmp_path / "staging", "journalPet", "Rejected")
    app = start(AppSettings())
    transaction = _swap(target, staged)
    barrier = Event()
    monkeypatch.setattr(barrier, "wait", lambda *_: pytest.fail("GUI waited for an active reader"))
    monkeypatch.setattr(app.render_resources, "invalidate_directory", lambda _: (barrier,))
    monkeypatch.setattr(app, "_refresh_pets", lambda **_: False)
    try:
        with pytest.raises(RuntimeError):
            app._verify_pack_install(app.pet_store, "journalPet", "standard", transaction)
        qtbot.wait(40)
        assert "Rejected" in (target / "pet.json").read_text(encoding="utf-8")
        assert app._pack_media_blocked(target / "pet.json")
        assert not transaction.rollback()  # The downloader also cannot bypass the reader.
        barrier.set()
        qtbot.waitUntil(lambda: target.exists() and not app._pack_media_blocked(target / "pet.json"))
        assert "Original" in (target / "pet.json").read_text(encoding="utf-8")
    finally:
        barrier.set()
        transaction.rollback()


def test_shutdown_deadline_bounds_both_shared_lanes_and_retains_active_reads(desktop, qtbot):
    start, _, _ = desktop
    app = start()
    resources = app.render_resources
    revision = app.primary_instance.pack_revision
    idle_image = app.primary_instance._default_idle_frame.image
    release = Event()
    entered = (Event(), Event())
    exited = (Event(), Event())

    def blocking_native_read(index):
        def read():
            entered[index].set()
            assert release.wait(5)
            return idle_image

        try:
            resources.read_image(revision, ("blocked", index), 16, read)
        finally:
            exited[index].set()

    try:
        for index in range(2):
            resources.schedule(object(), lambda index=index: blocking_native_read(index), strip=bool(index), priority=0)
        qtbot.waitUntil(lambda: all(item.is_set() for item in entered))
        start_time = monotonic()
        app.shutdown()
        assert monotonic() - start_time < 1.7
        assert not any(item.is_set() for item in exited)
        assert resources.metrics()["inflight_reads"] == 2
    finally:
        release.set()
        assert resources.wait_for_workers(monotonic() + 2)
    assert all(item.is_set() for item in exited)
    assert resources.metrics()["inflight_reads"] == 0


@pytest.mark.parametrize("background", [False, True])
def test_v05_failed_second_release_never_swaps_and_recovers_other_pets(
    desktop, qtbot, monkeypatch, background,
):
    start, _, _ = desktop
    app = start(AppSettings())
    first = app.primary_instance
    second = app.spawn_pet(first.pet_id, instance_id=SECOND)
    third = app.spawn_pet(first.pet_id, instance_id="p_a3")
    target = first.catalog.manifest_path.parent
    releases, restores, swaps = [], [], []
    gui = get_ident()

    for pet in (first, second, third):
        def release(*args, pet=pet, original=pet.release_pack_media, **kwargs):
            releases.append((pet, get_ident()))
            original(*args, **kwargs)
            if pet is second:
                raise OSError("injected release")

        def restore(*args, pet=pet, original=pet.resume_pack_media, **kwargs):
            restores.append(pet)
            original(*args, **kwargs)
            if pet is second:
                raise RuntimeError("injected recovery")

        monkeypatch.setattr(pet, "release_pack_media", release)
        monkeypatch.setattr(pet, "resume_pack_media", restore)
    monkeypatch.setattr(PackInstallTransaction, "swap", lambda *a, **kw: swaps.append(True))

    def install():
        with app._voice_files.changing(target, Event(), installing_pet=first.pet_id):
            PackInstallTransaction.swap()

    if background:
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(install)
            qtbot.waitUntil(job.done)
            with pytest.raises(OSError, match="injected release"):
                job.result()
    else:
        with pytest.raises(OSError, match="injected release"):
            install()
    qtbot.waitUntil(lambda: not app._pack_changes)
    assert not swaps and releases == [(pet, gui) for pet in (first, second, third)]
    assert restores == [first, second, third]
    assert app._prepare_directory_media(first.definition, lambda: "open") == "open"
    assert all(pet.animation_timer.isActive() for pet in (first, second, third))


@pytest.mark.parametrize("when", ["queued", "running", "barrier"])
def test_v05_cancel_release_never_overtakes_gui_or_readers(qtbot, tmp_path, when):
    owner = QObject()
    started, cancel, barrier = Event(), Event(), Event()
    order = []

    def release(change):
        order.append("started")
        change.release_barriers += (barrier,)
        if when == "running":
            cancel.set()
            assert not change.finished.wait(0.12)
        order.append("released")

    access = PackFileAccess(owner, release=release)
    access.releaseRequested.connect(lambda _: order.append("observed"))
    access.changeFinished.connect(lambda _: order.append("finished"))

    def swap():
        started.set()
        with access.changing(tmp_path / "pack", cancel):
            order.append("swap")

    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(swap)
        try:
            assert started.wait(2)
            if when == "queued":
                cancel.set()
                with pytest.raises(DownloadCancelledError):
                    job.result(timeout=2)
            elif when == "barrier":
                qtbot.waitUntil(lambda: "observed" in order)
                assert not job.done()
                barrier.set()
            qtbot.waitUntil(job.done)
        finally:
            cancel.set()
            barrier.set()
    qtbot.waitUntil(lambda: "finished" in order)
    if when == "barrier":
        job.result()
        assert order == ["started", "released", "observed", "swap", "finished"]
    else:
        with pytest.raises(DownloadCancelledError):
            job.result()
        assert order == (["finished"] if when == "queued" else ["started", "released", "observed", "finished"])


def test_v05_storage_release_failure_reopens_readers_and_restores_timers(desktop, qtbot, tmp_path, monkeypatch):
    start, store, root = desktop
    app = start(AppSettings())
    qtbot.waitUntil(lambda: not app._storage_downloads_active())
    initial = store.path.read_bytes()
    pet = app.primary_instance
    release = pet.release_pack_media
    app._preview_warmup.start(10000)

    def fail(*args, **kwargs):
        release(*args, **kwargs)
        raise RuntimeError("storage media failure")

    monkeypatch.setattr(pet, "release_pack_media", fail)
    with qtbot.waitSignal(app.storage_migration.migrationCompleted) as result:
        app.switch_pack_storage(tmp_path / "new-root", migrate_existing=False)
    assert result.args[0] is False and "storage media failure" in result.args[1]
    assert app.active_storage_root() == root and not app._pack_changes
    assert app._preview_warmup.isActive() and store.path.read_bytes() == initial


def test_v03_host_tracks_inflight_retirement_to_its_shutdown_deadline(desktop, tmp_path, monkeypatch):
    from time import monotonic

    start, _, root = desktop
    target = _install_test_pet(root / "pets", "journalPet", "Previous")
    staged = _install_test_pet(tmp_path / "staging", "journalPet", "Candidate")
    app = start(AppSettings())
    access = app._voice_files
    entered, release = Event(), Event()
    transaction = _swap(target, staged, access)
    original = _pack_archive_io.PackSwapJournal.finish

    def gated_finish(journal, *args, **kwargs):
        entered.set()
        assert release.wait(5)
        original(journal, *args, **kwargs)

    monkeypatch.setattr(_pack_archive_io.PackSwapJournal, "finish", gated_finish)
    try:
        transaction.commit()
        assert entered.wait(2)
        assert not access.wait_for_retirements(monotonic())
        assert transaction.committed and transaction._journal.path.is_file()
    finally:
        release.set()
        app.shutdown()
    assert access.wait_for_retirements(monotonic())
    assert not transaction._journal.path.exists() and not transaction._journal.backup.exists()
