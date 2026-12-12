import hashlib
import json
import os
from pathlib import Path
import stat
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app_support import _install_test_pet
from shiyi_desktop_pet import _pack_archive_io as archive, _predecessor, hd_pack_service, storage_service as storage
from shiyi_desktop_pet.hd_pack_service import (
    PackInstallTransaction, _PACK_INSTALL_LOCK, _pack_swap_busy, cleanup_previous_packs,
)
from shiyi_desktop_pet.modular_pack_service import MusicPackController, cleanup_modular_pack_staging
from shiyi_desktop_pet.music_pack import BUILTIN_MUSIC_CATALOG_NAME, load_builtin_music_library
from shiyi_desktop_pet.settings import AppSettings, SettingsStore


def _source(root):
    pack = root / "pets" / "alpha"
    (pack / "nested").mkdir(parents=True)
    (pack / "pet.json").write_bytes(b"{}")
    (pack / "nested" / "asset").write_bytes(b"original")
    return pack


def _migrate(qtbot, source, target, commit):
    controller = storage.StorageMigrationController(commit_callback=commit)
    with qtbot.waitSignal(controller.migrationCompleted, timeout=5000) as result:
        assert controller.start_switch(source, target, migrate_existing=True)
    return result.args


def _swap_pack(target, staged):
    digest, size = archive.pack_content_digest(staged)
    with _PACK_INSTALL_LOCK:
        return PackInstallTransaction.swap(
            target, staged, {"sha256": "a" * 64, "size_bytes": 123, "installed_size_bytes": size},
            None, None, content_sha256=digest,
        )


def _commit_pack(store, transaction):
    with store.committing_install(transaction.transaction_id, transaction.prepare_commit):
        store.save(AppSettings())
    transaction.commit(settings_transaction_id=transaction.transaction_id)


@pytest.mark.parametrize("namespace", ["pets", "hd-packs", "uhd-packs", "addon-packs/alpha", "music-packs"])
def test_v01_pack_overwrite_preserves_unknown_predecessor_bytes(qtbot, tmp_path, namespace):
    root = tmp_path / "storage" / namespace
    staged = tmp_path / "staging" / "upgrade"
    target = root / staged.name
    for directory in (target, staged):
        (directory / "nested").mkdir(parents=True)
        (directory / "nested" / "empty").mkdir()
        (directory / "nested" / "asset").write_bytes(b"same length")
    original = b"user edited"
    (target / "nested" / "asset").write_bytes(original)
    (target / "extra.txt").write_bytes(b"private")
    receipt = {"sha256": "b" * 64, "size_bytes": 123, "installed_size_bytes": len(original)}
    archive.write_pack_record(target / archive.PACK_RECEIPT_NAME, receipt)
    transaction = _swap_pack(target, staged)
    transaction.commit()
    qtbot.waitUntil(lambda: not _pack_swap_busy(target))

    assert transaction.committed
    assert sorted(root.iterdir()) == [target]
    assert (target / "nested" / "asset").read_bytes() == b"same length"
    assert not (target / "extra.txt").exists()
    copies = [path for path in tmp_path.rglob("extra.txt") if root not in path.parents]
    assert len(copies) == 1
    restored = copies[0].parent
    assert copies[0].read_bytes() == b"private"
    assert hashlib.sha256((restored / "nested" / "asset").read_bytes()).digest() == hashlib.sha256(original).digest()
    assert (restored / "nested" / "empty").is_dir()
    assert archive.read_pack_record(restored / archive.PACK_RECEIPT_NAME) == receipt


def test_v02_unreadable_predecessor_does_not_enter_swap(tmp_path, monkeypatch):
    target = _install_test_pet(tmp_path / "storage" / "pets", "alpha", "Previous")
    staged = _install_test_pet(tmp_path / "staging", "alpha", "Candidate")
    asset = target / "only-copy"
    asset.write_bytes(b"private")
    original_open = os.open
    original_replace = archive.durable_pack_replace
    swaps = []

    def fail_read(path, *args, **kwargs):
        if Path(path) == asset:
            raise OSError("predecessor unreadable")
        return original_open(path, *args, **kwargs)

    def record_swap(source, destination):
        if Path(source).is_dir():
            swaps.append((source, destination))
        original_replace(source, destination)

    monkeypatch.setattr(os, "open", fail_read)
    monkeypatch.setattr(archive, "durable_pack_replace", record_swap)
    try:
        transaction = _swap_pack(target, staged)
    except OSError:
        pass
    else:
        transaction.rollback()
        pytest.fail("Unreadable user files were swapped")
    assert swaps == []
    assert asset.read_bytes() == b"private"


@pytest.mark.parametrize("fault", ["no-space", "incorrect-copy", "after-predecessor-rename"])
def test_v02_failed_preservation_restores_original(qtbot, tmp_path, monkeypatch, fault):
    target = _install_test_pet(tmp_path / "storage" / "pets", "alpha", "Previous")
    staged = _install_test_pet(tmp_path / "staging", "alpha", "Candidate")
    original = target.stat()
    asset = target / "only-copy"
    asset.write_bytes(b"private")
    replace_path = archive.durable_pack_replace
    copy_file = archive.shutil.copyfileobj
    swaps = []

    def inject_rename(source, destination):
        replace_path(source, destination)
        if destination.name.startswith(".previous-"):
            swaps.append("predecessor")
            if fault == "after-predecessor-rename":
                (destination / "new-file").write_bytes(b"late user file")
        elif source == staged and destination == target:
            swaps.append("successor")

    def corrupt_copy(reader, writer, count):
        if Path(reader.name) == asset:
            writer.write(b"corrupt")
        else:
            copy_file(reader, writer, count)

    monkeypatch.setattr(archive, "durable_pack_replace", inject_rename)
    if fault == "no-space":
        monkeypatch.setattr(archive.shutil, "disk_usage", lambda _path: SimpleNamespace(free=0))
    elif fault == "incorrect-copy":
        monkeypatch.setattr(archive.shutil, "copyfileobj", corrupt_copy)

    with pytest.raises(OSError):
        _swap_pack(target, staged)
    qtbot.waitUntil(lambda: not _pack_swap_busy(target))
    assert os.path.samestat(target.stat(), original)
    assert (target / "only-copy").read_bytes() == b"private"
    if fault == "after-predecessor-rename":
        assert swaps == ["predecessor", "successor"]
        assert (target / "new-file").read_bytes() == b"late user file"
    else:
        assert swaps == []


@pytest.mark.parametrize("legacy_phase", ["pending", "retiring"])
def test_v03_legacy_retirement_keeps_unproven_old_contents(qtbot, tmp_path, monkeypatch, legacy_phase):
    root = tmp_path / "storage" / "hd-packs"
    target = _install_test_pet(root, "alpha", "Previous")
    staged = _install_test_pet(tmp_path / "staging", "alpha", "Candidate")
    original = b"user content"
    (target / "private.txt").write_bytes(original)
    transaction = _swap_pack(target, staged)
    journal = transaction._journal
    replace_path = archive.durable_pack_replace

    def interrupt_retirement(source, destination):
        if destination == journal.retirement:
            raise OSError("retirement interrupted")
        replace_path(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(archive, "durable_pack_replace", interrupt_retirement)
        transaction.commit()
        qtbot.waitUntil(lambda: not _pack_swap_busy(target))
    payload = archive.read_pack_record(journal.path)
    legacy = {key: payload[key] for key in (
        "candidate", "predecessor", "receipt", "content_sha256", "previous_settings_digest", "standalone_commit",
    )}
    legacy.update(version=1, phase=legacy_phase)
    archive.write_pack_record(journal.path, legacy)
    original_path = journal.backup
    if legacy_phase == "retiring":
        replace_path(journal.backup, journal.retirement)
        original_path = journal.retirement

    for _ in range(2):
        assert not cleanup_previous_packs(root)
    legacy.update(standalone_commit=False, previous_settings_digest="b" * 64)
    archive.write_pack_record(journal.path, legacy)
    assert cleanup_previous_packs(root) == {target}
    settings = archive.InstallSettingsState(journal.transaction_id, "c" * 64)
    assert not cleanup_previous_packs(root, settings=settings)
    # Legacy recovery has no authority to clean the old path. A replacement
    # there cannot invalidate an independently verified committed successor.
    displaced = tmp_path / "unproven-previous"
    original_path.rename(displaced)
    original_path.mkdir()
    (original_path / "independent").write_bytes(b"unrelated")
    assert not cleanup_previous_packs(root, settings=settings)
    assert (original_path / "independent").read_bytes() == b"unrelated"
    original_path.rename(tmp_path / "unrelated")
    displaced.rename(original_path)
    receipt = target / archive.PACK_RECEIPT_NAME
    receipt.write_bytes(b"{}")
    assert cleanup_previous_packs(root, settings=settings) == {target}
    archive.write_pack_record(receipt, journal.receipt)
    (target / "extra").write_bytes(b"changed")
    assert cleanup_previous_packs(root, settings=settings) == {target}
    assert (original_path / "private.txt").read_bytes() == original
    assert journal.path.is_file()


def test_v03_retirement_refuses_to_delete_a_late_unknown_file(qtbot, tmp_path, monkeypatch):
    root = tmp_path / "storage" / "hd-packs"
    target = _install_test_pet(root, "alpha", "Previous")
    staged = _install_test_pet(tmp_path / "staging", "alpha", "Candidate")
    original = b"old user file"
    (target / "private.txt").write_bytes(original)
    transaction = _swap_pack(target, staged)
    journal = transaction._journal
    replace_path = archive.durable_pack_replace

    def inject_late_file(source, destination):
        replace_path(source, destination)
        if destination == journal.retirement:
            (destination / "late.txt").write_bytes(b"new user file")

    with monkeypatch.context() as patch:
        patch.setattr(archive, "durable_pack_replace", inject_late_file)
        transaction.commit()
        qtbot.waitUntil(lambda: not _pack_swap_busy(target))
    assert transaction.committed
    assert cleanup_previous_packs(root) == {target}
    assert (journal.retirement / "late.txt").read_bytes() == b"new user file"
    assert (journal.retirement / "private.txt").read_bytes() == original
    copy = Path(journal.predecessor_proof["backup"]) / "original" / "private.txt"
    assert hashlib.sha256(copy.read_bytes()).digest() == hashlib.sha256(original).digest()


def test_second_install_preserves_commit_proof_for_retiring_pack(qtbot, tmp_path, monkeypatch):
    root = tmp_path / "pets"
    first = _install_test_pet(root, "first", "Previous")
    stage_first = _install_test_pet(tmp_path / "staging", "first", "New First")
    stage_second = _install_test_pet(tmp_path / "staging", "second", "New Second")
    stage_third = _install_test_pet(tmp_path / "staging", "third", "New Third")
    second = root / "second"
    store = SettingsStore(tmp_path / "settings.ini")
    store.save(AppSettings())
    first_install = _swap_pack(first, stage_first)
    second_install = _swap_pack(second, stage_second)
    started = threading.Event()
    crash = threading.Event()
    digest = archive.pack_content_digest

    def interrupt_first_retirement(directory):
        if directory == first:
            started.set()
            if crash.wait(5):
                raise OSError("process exited before predecessor verification")
        return digest(directory)

    with monkeypatch.context() as patch:
        patch.setattr(archive, "pack_content_digest", interrupt_first_retirement)
        _commit_pack(store, first_install)
        try:
            assert started.wait(5)
            assert first_install.committed and _pack_swap_busy(first)
            _commit_pack(store, second_install)
            assert second_install.committed and not second_install._journal.path.exists()
            third_install = _swap_pack(root / "third", stage_third)
            _commit_pack(store, third_install)
            store.save(AppSettings(gaze_enabled=False))
        finally:
            crash.set()
            qtbot.waitUntil(lambda: not _pack_swap_busy(first))

    journal = first_install._journal
    assert archive.read_pack_record(journal.path)["phase"] == "pending"
    assert journal.backup.is_dir()
    # A journal written before retirement phases were introduced is pending.
    legacy = archive.read_pack_record(journal.path)
    del legacy["phase"]
    archive.write_pack_record(journal.path, legacy)
    restarted_store = SettingsStore(store.path)
    state = restarted_store.read_install_state()
    assert state.transaction_id == third_install.transaction_id
    assert state.previous_transaction_ids == {first_install.transaction_id}
    assert not cleanup_previous_packs(root, settings=state)
    assert not journal.path.exists() and not journal.backup.exists()
    assert json.loads((first / "pet.json").read_text(encoding="utf-8"))["displayName"] == "New First"
    assert json.loads((second / "pet.json").read_text(encoding="utf-8"))["displayName"] == "New Second"


@pytest.mark.parametrize("fault", ["malformed", "unreadable"])
def test_unreadable_or_malformed_older_install_proof_blocks_new_commit(tmp_path, monkeypatch, fault):
    store = SettingsStore(tmp_path / "settings.ini")
    store.save(AppSettings())
    good_id = uuid4().hex
    document = store.path.read_text(encoding="utf-8").replace(
        "[settings]", f"[settings]\npack_install_transaction = {good_id}\n"
        "pack_install_previous_transactions = invalid-id",
    )
    if fault == "malformed":
        store.path.write_text(document, encoding="utf-8")
    original = store.path.read_bytes()
    native_open = Path.open

    def deny_read(path, *args, **kwargs):
        if path == store.path:
            raise PermissionError(path)
        return native_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if fault == "unreadable":
            patch.setattr(Path, "open", deny_read)
        assert store.read_install_state() is None
        with store.committing_install(uuid4().hex, lambda _: pytest.fail("Uncertain INI proof replaced")):
            with pytest.raises(OSError, match="无法确认"):
                store.save(AppSettings())
    assert store.path.read_bytes() == original


@pytest.mark.parametrize("fault", ["unreadable", "malformed", "missing_proof"])
def test_plain_settings_save_preserves_proof_for_retiring_pack(qtbot, tmp_path, monkeypatch, fault):
    root = tmp_path / "pets"
    target = _install_test_pet(root, "alpha", "Previous")
    staged = _install_test_pet(tmp_path / "staging", "alpha", "Candidate")
    store = SettingsStore(tmp_path / "settings.ini")
    store.save(AppSettings())
    previous_ini = store.path.read_bytes()
    transaction = _swap_pack(target, staged)
    journal = transaction._journal
    started = threading.Event()
    crash = threading.Event()
    native_open = Path.open

    def interrupt_verification(_):
        started.set()
        crash.wait(5)
        raise OSError("process exited before predecessor verification")

    def deny_read(path, *args, **kwargs):
        if path == store.path:
            raise PermissionError(path)
        return native_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(archive, "pack_content_digest", interrupt_verification)
        _commit_pack(store, transaction)
        committed_ini = store.path.read_bytes()
        try:
            assert started.wait(5) and _pack_swap_busy(target)
            if fault == "unreadable":
                with monkeypatch.context() as io_fault:
                    io_fault.setattr(Path, "open", deny_read)
                    # A new store has no in-memory retirement acknowledgements.
                    with pytest.raises(OSError, match="无法确认"):
                        SettingsStore(store.path).save(AppSettings(gaze_enabled=False))
                assert store.path.read_bytes() == committed_ini
            else:
                invalid_ini = committed_ini + b"\n[damaged" if fault == "malformed" else previous_ini
                store.path.write_bytes(invalid_ini)
                with pytest.raises(OSError, match="无法确认"):
                    store.save(AppSettings(gaze_enabled=False))
                assert store.path.read_bytes() == invalid_ini
                store.path.write_bytes(committed_ini)
        finally:
            crash.set()
            qtbot.waitUntil(lambda: not _pack_swap_busy(target))

    state = SettingsStore(store.path).read_install_state()
    assert state.proves_commit(transaction.transaction_id)
    assert not cleanup_previous_packs(root, settings=state)
    assert not journal.path.exists() and not journal.backup.exists()
    assert json.loads((target / "pet.json").read_text(encoding="utf-8"))["displayName"] == "Candidate"


def test_plain_settings_save_recovers_malformed_legacy_ini_without_pending_install(tmp_path):
    store = SettingsStore(tmp_path / "settings.ini")
    store.path.write_text("[damaged", encoding="utf-8")
    assert store.read_install_state() is None
    store.save(AppSettings(gaze_enabled=False))
    assert store.read_install_state() is not None
    assert store.load().gaze_enabled is False


def _test_music_pack(root, title):
    directory = root / "score"
    directory.mkdir(parents=True)
    (directory / "score.ogg").write_bytes(b"OggS")
    (directory / BUILTIN_MUSIC_CATALOG_NAME).write_text(json.dumps({
        "schemaVersion": 1, "tracks": [{"id": "score", "title": title, "file": "score.ogg"}],
    }), encoding="utf-8")
    assert load_builtin_music_library(directory)
    return directory


def test_startup_resumes_interrupted_music_removal_by_directory_identity(qtbot, tmp_path, monkeypatch):
    root = tmp_path / "music-packs"
    target = _test_music_pack(root, "Removed")
    controller = MusicPackController(music_packs_root=root)
    interrupted = threading.Event()
    rmtree = archive.shutil.rmtree

    def interrupt_deletion(path, *args, **kwargs):
        if path.parent == root and path.name.startswith(".removed-"):
            (path / BUILTIN_MUSIC_CATALOG_NAME).unlink()
            interrupted.set()
            raise OSError("interrupted after deleting the manifest")
        return rmtree(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(archive.shutil, "rmtree", interrupt_deletion)
        with qtbot.waitSignal(controller.packRemoved):
            assert controller.remove_pack("score")
        record, = root.glob(".removal-*.json")
        assert archive.read_pack_record(record)["standalone"] is True
        assert interrupted.wait(3)

    removed, = root.glob(".removed-*")
    assert not target.exists() and (removed / "score.ogg").exists()
    _test_music_pack(root, "Reinstalled")
    legacy = root / f".removed-score-{uuid4().hex}"
    legacy.mkdir()
    # A replacement at the recorded name is not the partially deleted tree.
    displaced = tmp_path / "displaced"
    removed.rename(displaced)
    removed.mkdir()
    (removed / "keep.txt").write_bytes(b"other directory")
    assert not cleanup_modular_pack_staging(tmp_path / "addons", root)
    assert (removed / "keep.txt").read_bytes() == b"other directory"
    assert record.is_file()
    assert load_builtin_music_library(target)[0].title == "Reinstalled"
    removed.rename(tmp_path / "unrelated")
    displaced.rename(removed)

    assert not cleanup_modular_pack_staging(tmp_path / "addons", root)
    assert not removed.exists() and not record.exists()
    assert legacy.is_dir() and load_builtin_music_library(target)[0].title == "Reinstalled"


def test_interrupted_uncommitted_pack_removal_restores_original(tmp_path):
    root = tmp_path / "pets"
    target = _install_test_pet(root, "alpha", "Original")
    journal = archive.PackRemovalJournal.begin(target)
    archive.durable_pack_replace(target, journal.removed)

    assert not cleanup_previous_packs(root)
    assert not journal.path.exists() and not journal.removed.exists()
    assert json.loads((target / "pet.json").read_text(encoding="utf-8"))["displayName"] == "Original"


@pytest.mark.parametrize("committed", [False, True], ids=["before_ini", "after_ini"])
def test_startup_recovers_all_removed_tiers_using_one_settings_commit(tmp_path, monkeypatch, committed):
    roots = (tmp_path / "pets", tmp_path / "hd-packs")
    targets = tuple(_install_test_pet(root, "alpha", "Original") for root in roots)
    store = SettingsStore(tmp_path / "settings.ini")
    original = AppSettings(pet_id="alpha", hd_pack_pets=frozenset({"alpha"}))
    store.save(original)
    if committed:
        cleanup = []
        write_record = archive.write_pack_record

        def write_before_ini(path, payload):
            if path.name.startswith(".removal-"):
                assert not store.read_install_state().transaction_id
            write_record(path, payload)

        monkeypatch.setattr(archive, "write_pack_record", write_before_ini)
        monkeypatch.setattr(hd_pack_service, "_retire_pack_directories",
                            lambda journals, retired: cleanup.append((journals, retired)))
        with hd_pack_service.quarantine_pack_directories(targets, settings_store=store):
            store.save(AppSettings())
        # Simulate process exit before the queued retirement deletes anything.
        (journals, retired), = cleanup
        assert not retired.is_set()
        token = store.read_install_state().transaction_id
        assert token and {journal.token for journal in journals} == {token}
        # A later transaction must retain the first proof while cleanup is incomplete.
        with store.committing_install(uuid4().hex, lambda _: None):
            store.save(AppSettings(gaze_enabled=False))
    else:
        token = uuid4().hex
        journals = tuple(archive.PackRemovalJournal.begin(target, token=token) for target in targets)
        previous_digest = store.read_install_state().digest
        for journal in journals:
            archive.durable_pack_replace(journal.directory, journal.removed)
            journal.bind_settings(previous_digest)

    state = store.read_install_state()
    assert state.proves_commit(token) is committed
    for root in roots:
        assert not cleanup_previous_packs(root, settings=state)
    for journal in journals:
        assert journal.directory.exists() is not committed
        assert not journal.path.exists() and not journal.removed.exists()
    assert store.load().pet_id == ("shiyi" if committed else "alpha")


def test_removal_cleanup_revalidates_ancestors_before_deleting(tmp_path, monkeypatch):
    root = tmp_path / "music-packs"
    target = _test_music_pack(root, "Original")
    journal = archive.PackRemovalJournal.begin(target, standalone=True)
    archive.durable_pack_replace(target, journal.removed)
    path_info = archive.path_info

    def reject_reparse(path):
        if path == root:
            raise ValueError("ancestor changed to a reparse point")
        return path_info(path)

    monkeypatch.setattr(archive, "path_info", reject_reparse)
    with pytest.raises(ValueError, match="ancestor changed"):
        journal.finish(committed=True)
    assert (journal.removed / "score.ogg").read_bytes() == b"OggS"
    assert journal.path.is_file()


@pytest.mark.parametrize("kind", ["hd", "music"])
@pytest.mark.parametrize("crash_point", ["before_rename", "during_delete", "after_delete", "after_delete_v1"])
def test_verified_predecessor_retirement_resumes_by_identity(qtbot, tmp_path, monkeypatch, kind, crash_point):
    source = tmp_path / "source"
    if kind == "hd":
        root = source / "hd-packs"
        target = _install_test_pet(root, "alpha", "Previous")
        staged = _install_test_pet(tmp_path / "staging", "alpha", "Candidate")
        manifest = "pet.json"
        recover = lambda: cleanup_previous_packs(root)
    else:
        root = source / "music-packs"
        target = _test_music_pack(root, "Previous")
        staged = _test_music_pack(tmp_path / "staging", "Candidate")
        manifest = BUILTIN_MUSIC_CATALOG_NAME
        recover = lambda: cleanup_modular_pack_staging(source / "addon-packs", root)

    (target / "zzz-tail").write_bytes(b"retire on restart")
    transaction = _swap_pack(target, staged)
    journal = transaction._journal
    candidate = (target / manifest).read_bytes()
    predecessor = journal.backup.stat()
    replace_path = archive.durable_pack_replace
    retire = _predecessor.retire_verified_file
    rmdir = Path.rmdir
    calls = []

    def interrupt_rename(source, destination):
        if destination == journal.retirement:
            assert archive.read_pack_record(journal.path)["phase"] == "retiring"
            assert os.path.samestat(source.stat(), predecessor)
            if crash_point == "before_rename":
                calls.append(crash_point)
                raise OSError("process exited before retirement rename")
        replace_path(source, destination)

    def check_retirement(path):
        assert path == journal.retirement and not journal.backup.exists()
        assert os.path.samestat(path.stat(), predecessor)
        assert archive.read_pack_record(journal.path)["phase"] == "retiring"
        calls.append(crash_point)

    def interrupt_delete(source, *args, **kwargs):
        retire(source, *args, **kwargs)
        if crash_point == "during_delete" and source == journal.retirement / manifest:
            check_retirement(source.parent)
            assert (source.parent / "zzz-tail").read_bytes() == b"retire on restart"
            raise OSError("process exited while retiring predecessor")

    def interrupt_after_delete(path):
        if crash_point in ("after_delete", "after_delete_v1") and path == journal.retirement:
            check_retirement(path)
            rmdir(path)
            raise OSError("process exited after retiring predecessor")
        rmdir(path)

    with monkeypatch.context() as patch:
        patch.setattr(archive, "durable_pack_replace", interrupt_rename)
        patch.setattr(_predecessor, "retire_verified_file", interrupt_delete)
        patch.setattr(Path, "rmdir", interrupt_after_delete)
        transaction.commit()
        qtbot.waitUntil(lambda: not _pack_swap_busy(target))

    assert calls == [crash_point]
    assert journal.path.exists()
    if crash_point == "after_delete_v1":
        legacy = archive.read_pack_record(journal.path)
        assert legacy["phase"] == "retiring" and legacy["standalone_commit"]
        legacy["version"] = 1
        for field in ("predecessor_proof", "rejected_phase", "rejected_proof"):
            legacy.pop(field)
        archive.write_pack_record(journal.path, legacy)
        assert not journal.backup.exists() and not journal.retirement.exists()
        journal.rejected.mkdir()
        (journal.rejected / "private").write_bytes(b"keep")
        assert not recover()
        assert journal.path.is_file() and (journal.rejected / "private").read_bytes() == b"keep"
        journal.rejected.rename(tmp_path / "displaced-rejected")

        lstat = Path.lstat

        def unavailable(path):
            if path == journal.retirement:
                raise PermissionError("cannot establish absence")
            return lstat(path)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "lstat", unavailable)
            recover()
            assert journal.path.is_file()
    if crash_point == "during_delete":
        assert journal.retirement.is_dir() and not (journal.retirement / manifest).exists()
        assert (journal.retirement / "zzz-tail").read_bytes() == b"retire on restart"
        native_lstat = Path.lstat

        def reparse(path):
            info = native_lstat(path)
            if path == journal.retirement:
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return info

        with monkeypatch.context() as patch:
            patch.setattr(Path, "lstat", reparse)
            assert recover() == {target}
        assert journal.retirement.is_dir() and journal.path.exists()
        displaced = tmp_path / "verified-predecessor"
        journal.retirement.rename(displaced)
        journal.retirement.mkdir()
        unrelated = journal.retirement / "unrelated"
        unrelated.write_bytes(b"keep")
        assert recover() == {target}
        assert unrelated.read_bytes() == b"keep" and journal.path.exists()
        journal.retirement.rename(tmp_path / "unrelated-directory")
        displaced.rename(journal.retirement)
    with pytest.raises(ValueError, match="无法确认"):
        storage._ensure_no_unresolved_installs(source)
    assert not recover()
    assert not journal.path.exists() and not journal.backup.exists() and not journal.retirement.exists()
    assert (target / manifest).read_bytes() == candidate
    storage._ensure_no_unresolved_installs(source)
    if crash_point == "after_delete_v1":
        assert not recover()
        stage = tmp_path / "reinstall"
        replacement = (_install_test_pet(stage, "alpha", "Reinstalled") if kind == "hd"
                       else _test_music_pack(stage, "Reinstalled"))
        expected = (replacement / manifest).read_bytes()
        reinstall = _swap_pack(target, replacement)
        reinstall.commit()
        qtbot.waitUntil(lambda: not _pack_swap_busy(target))
        assert not reinstall._journal.path.exists() and (target / manifest).read_bytes() == expected
        destination = tmp_path / "migrated"
        ok, message = _migrate(qtbot, source, destination, lambda *_: None)
        assert ok, message
        assert (destination / target.relative_to(source) / manifest).read_bytes() == expected


def test_rollback_retains_journal_until_rejected_cleanup_recovers(qtbot, tmp_path, monkeypatch):
    root = tmp_path / "pets"
    target = _install_test_pet(root, "alpha", "Previous")
    staged = _install_test_pet(tmp_path / "staging", "alpha", "Rejected")
    (staged / "zzz-tail").write_bytes(b"still pending")
    predecessor = target.stat()
    store = SettingsStore(tmp_path / "settings.ini")
    store.save(AppSettings())
    transaction = _swap_pack(target, staged)
    settings_state = store.read_install_state()
    transaction.prepare_commit(settings_state.digest)
    journal = transaction._journal
    retire = _predecessor.retire_verified_file

    def interrupt_cleanup(source, *args, **kwargs):
        retire(source, *args, **kwargs)
        if source == journal.rejected / "pet.json":
            assert archive.read_pack_record(journal.path)["phase"] == "rolled_back"
            assert os.path.samestat(target.stat(), predecessor)
            raise OSError("process exited while deleting rejected candidate")

    with monkeypatch.context() as patch:
        patch.setattr(_predecessor, "retire_verified_file", interrupt_cleanup)
        assert transaction.rollback(settings=settings_state)
        qtbot.waitUntil(lambda: not _pack_swap_busy(target))

    assert journal.path.exists() and journal.rejected.is_dir()
    assert not (journal.rejected / "pet.json").exists()
    assert (journal.rejected / "zzz-tail").read_bytes() == b"still pending"
    delayed_cleanup = archive.PackSwapJournal.load(target, journal.transaction_id, journal.path)
    displaced = tmp_path / "recorded-rejected"
    journal.rejected.rename(displaced)
    journal.rejected.mkdir()
    unrelated = journal.rejected / "unrelated"
    unrelated.write_bytes(b"keep")
    store.save(AppSettings(gaze_enabled=False))
    assert store.read_install_state().digest != settings_state.digest
    with pytest.raises(ValueError, match="无法确认"):
        storage._ensure_no_unresolved_installs(tmp_path)
    assert cleanup_previous_packs(root, settings=store.read_install_state()) == {target}
    assert unrelated.read_bytes() == b"keep" and journal.path.exists()
    journal.rejected.rename(tmp_path / "unrelated-directory")
    displaced.rename(journal.rejected)
    assert not cleanup_previous_packs(root, settings=store.read_install_state())
    assert not journal.path.exists() and not journal.rejected.exists()
    assert os.path.samestat(target.stat(), predecessor)
    storage._ensure_no_unresolved_installs(tmp_path)

    newer = _swap_pack(target, _install_test_pet(tmp_path / "new-staging", "alpha", "New Candidate"))
    try:
        delayed_cleanup.finish_rollback()
        assert newer._journal.path.is_file() and newer._journal.backup.is_dir()
        assert json.loads((target / "pet.json").read_text(encoding="utf-8"))["displayName"] == "New Candidate"
    finally:
        assert newer.rollback()
        qtbot.waitUntil(lambda: not _pack_swap_busy(target))


@pytest.mark.parametrize("side,phase", [("source", "start"), ("target", "start"), ("target", "commit")])
def test_migration_cannot_separate_a_candidate_from_its_journal(qtbot, tmp_path, side, phase):
    source, target = tmp_path / "source", tmp_path / "target"
    original = _source(source)
    namespace = (source if side == "source" else target) / "addon-packs" / "alpha"
    token = "0" * 32
    journal = namespace / f".install-skin-{token}.json"
    backup = namespace / f".previous-skin-{token}" / "asset"

    def crash_artifacts(*_):
        backup.parent.mkdir(parents=True)
        backup.write_bytes(b"only rollback copy")
        journal.write_bytes(b"interrupted install")
        return ()

    if phase == "start":
        crash_artifacts()
    controller = storage.StorageMigrationController(
        prepare_callback=crash_artifacts if phase == "commit" else None,
        commit_callback=lambda *_: pytest.fail("rebound a root with an unresolved install"),
    )
    with qtbot.waitSignal(controller.migrationCompleted, timeout=5000) as result:
        assert controller.start_switch(source, target, migrate_existing=True)
    assert not result.args[0]
    assert backup.read_bytes() == b"only rollback copy"
    assert journal.read_bytes() == b"interrupted install"
    assert (original / "nested" / "asset").read_bytes() == b"original"
    assert not (target / "pets" / "alpha").exists()


@pytest.mark.parametrize("fault", ["unreadable", "directory-reparse", "hidden-tier-reparse"])
def test_migration_rejects_incomplete_inventory(qtbot, tmp_path, monkeypatch, fault):
    source, target = tmp_path / "source", tmp_path / "target"
    pack = _source(source)
    if fault == "unreadable":
        walk = os.walk
        def broken_walk(path, *, onerror=None, **kwargs):
            for entry in walk(path, **kwargs):
                if Path(entry[0]) == pack / "nested":
                    if onerror:
                        onerror(PermissionError("denied nested scan"))
                    continue
                yield entry
        monkeypatch.setattr(storage.os, "walk", broken_walk)
    else:
        lstat = Path.lstat
        unexpected = pack / "nested"
        if fault == "hidden-tier-reparse":
            unexpected = pack.parent / ".unknown"
            unexpected.mkdir()

        def junction(path):
            info = lstat(path)
            if path == unexpected:
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return info
        monkeypatch.setattr(Path, "lstat", junction)
    ok, _ = _migrate(qtbot, source, target, lambda *_: pytest.fail("incomplete inventory committed"))
    assert not ok
    assert (pack / "nested" / "asset").read_bytes() == b"original"


@pytest.mark.parametrize("fault", ["source-digest", "staged-digest", "new-source-file", "new-staged-file"])
def test_verification_covers_both_inventories_and_digests(qtbot, tmp_path, monkeypatch, fault):
    source, target = tmp_path / "source", tmp_path / "target"
    _source(source)
    verify = storage._verify_staging
    def inject(src, staged, inventory, digests):
        base = src if "source" in fault else staged
        asset = base / "pets" / "alpha" / "nested" / "asset"
        if fault.endswith("digest"):
            original = asset.stat()
            asset.write_bytes(b"tampered")
            os.utime(asset, ns=(original.st_atime_ns, original.st_mtime_ns))
        else:
            asset.with_name("late").write_bytes(b"keep")
        return verify(src, staged, inventory, digests)
    monkeypatch.setattr(storage, "_verify_staging", inject)
    ok, _ = _migrate(qtbot, source, target, lambda *_: pytest.fail("unverified staging committed"))
    assert not ok
    assert not (target / "pets" / "alpha").exists()


def test_retirement_preserves_late_changes_and_checks_committed_bytes(qtbot, tmp_path):
    src, dst = tmp_path / "source", tmp_path / "target"
    pack = _source(src)
    same = pack / "replaced"
    same.write_bytes(b"identical")
    guard = pack / "copy-changed"
    guard.write_bytes(b"guard")
    cache = src / "wallpapers"
    (cache / "objects").mkdir(parents=True)
    obj = cache / "objects" / (hashlib.sha256(b"image").hexdigest() + ".png")
    obj.write_bytes(b"image")
    (cache / "catalog.json").write_bytes(b"old")
    def after_swap(*_):
        asset = pack / "nested" / "asset"
        info = asset.stat()
        asset.write_bytes(b"modified")
        os.utime(asset, ns=(info.st_atime_ns, info.st_mtime_ns))
        (pack / "new").write_bytes(b"new")
        replacement = pack / "replacement.tmp"
        replacement.write_bytes(same.read_bytes())
        replacement.replace(same)
        (dst / guard.relative_to(src)).write_bytes(b"other")
        (cache / "catalog.json").write_bytes(b"new")
    ok, message = _migrate(qtbot, src, dst, after_swap)
    assert ok and "保留" in message
    assert (pack / "nested" / "asset").read_bytes() == b"modified"
    assert same.read_bytes() == b"identical" and (pack / "new").read_bytes() == b"new"
    assert guard.read_bytes() == b"guard" and (cache / "catalog.json").read_bytes() == b"new"
    assert not (pack / "pet.json").exists() and not obj.exists()
    assert (dst / "pets/alpha/nested/asset").read_bytes() == b"original"


def test_retirement_keeps_a_new_directory_entry_linked_to_the_original_file(qtbot, tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    pack = _source(source)
    nested, saved = pack / "nested", pack / "retained"

    def replace_parent(*_):
        nested.rename(saved)
        nested.mkdir()
        os.link(saved / "asset", nested / "asset")

    ok, message = _migrate(qtbot, source, target, replace_parent)
    assert ok and "保留" in message
    assert (saved / "asset").read_bytes() == (nested / "asset").read_bytes() == b"original"
    assert (target / "pets" / "alpha" / "nested" / "asset").read_bytes() == b"original"


def test_partial_usage_is_a_lower_bound_with_previous_complete_reading(qapp, tmp_path, monkeypatch):
    _source(tmp_path)
    secret_tier = tmp_path / "hd-packs"
    (secret_tier / "alpha").mkdir(parents=True)
    (secret_tier / "alpha/pet.json").write_bytes(b"unreadable")
    (tmp_path / "wallpapers").mkdir()
    complete = storage.measure_storage_usage(tmp_path)
    cache = storage.StorageUsageCache(tmp_path)
    cache._accept_measurement(0, storage.StorageMeasurement(complete, 999))
    lstat = Path.lstat
    def denied(path):
        if path in (secret_tier, tmp_path / "wallpapers"):
            raise PermissionError()
        return lstat(path)
    monkeypatch.setattr(Path, "lstat", denied)
    partial = storage.measure_storage_usage(tmp_path)
    cache.invalidate()
    cache._accept_measurement(1, storage.StorageMeasurement(partial, 888))
    assert partial.incomplete and partial.failed_categories == 2
    assert partial.total_bytes == 10 < complete.total_bytes
    assert cache.last_complete_usage is complete
    text = storage.format_usage_total(partial, cache.last_complete_usage)
    assert "至少 10 B" in text and "上次完整统计" in text and "2 类" in text
    cache.invalidate(tmp_path / "another")
    assert cache.last_complete_usage is None


def test_v03_new_entry_after_final_retirement_check_is_not_swept(qtbot, tmp_path, monkeypatch):
    from shiyi_desktop_pet import _predecessor

    target = _install_test_pet(tmp_path / "pets", "alpha", "Previous")
    staged = _install_test_pet(tmp_path / "stage", "alpha", "Candidate")
    transaction = _swap_pack(target, staged)
    journal = transaction._journal
    verify = _predecessor.verify_predecessor

    def final_check(path, proof, **kwargs):
        result = verify(path, proof, **kwargs)
        if path == journal.retirement:
            (path / "late").write_bytes(b"independent")
        return result

    monkeypatch.setattr(_predecessor, "verify_predecessor", final_check)
    transaction.commit()
    qtbot.waitUntil(lambda: not _pack_swap_busy(target))
    assert (journal.retirement / "late").read_bytes() == b"independent"
    assert journal.path.exists() and transaction.committed
    assert cleanup_previous_packs(target.parent) == {target}


@pytest.mark.skipif(os.name != "nt", reason="Windows named streams")
def test_v02_install_refuses_uninventoried_named_stream(tmp_path):
    target = _install_test_pet(tmp_path / "pets", "alpha", "Previous")
    staged = _install_test_pet(tmp_path / "stage", "alpha", "Candidate")
    stream = target / "pet.json:custom"
    stream.write_bytes(b"private")
    with pytest.raises(OSError):
        _swap_pack(target, staged)
    assert stream.read_bytes() == b"private" and staged.exists()


@pytest.mark.parametrize("entry", ["notes.txt", archive.PACK_RECEIPT_NAME])
def test_v03_rollback_does_not_delete_user_bytes_added_to_live_candidate(tmp_path, qtbot, entry):
    target = _install_test_pet(tmp_path / "pets", "alpha", "Old")
    staged = _install_test_pet(tmp_path / "staging", "alpha", "Candidate")
    before = (target / "pet.json").read_bytes()
    transaction = _swap_pack(target, staged)
    transaction.prepare_commit()
    (target / entry).write_bytes(b"added after publication")
    assert transaction.rollback()
    qtbot.waitUntil(lambda: not _pack_swap_busy(target))
    assert (target / "pet.json").read_bytes() == before
    assert list(target.parent.iterdir()) == [target]
    copies = [p for p in (tmp_path / ".desktop-companion-preserved").rglob(entry)
              if p.read_bytes() == b"added after publication"]
    assert len(copies) == 1 and (copies[0].parent.parent / "manifest.json").is_file()


@pytest.mark.parametrize("when", ["after_digest", "replace_same_bytes", "retired_empty", "rejected_empty"])
def test_v03_last_moment_writes_survive_install_cleanup(qtbot, tmp_path, monkeypatch, when):
    target = _install_test_pet(tmp_path / "pets", "alpha", "Previous")
    staged = _install_test_pet(tmp_path / "stage", "alpha", "Candidate")
    transaction = _swap_pack(target, staged)
    journal = transaction._journal
    transaction.prepare_commit()
    root = journal.retirement if when == "retired_empty" else journal.rejected
    late = root / "late"
    digest = archive.pack_content_digest
    iterdir = Path.iterdir
    injected = []

    def after_digest(path, *args, **kwargs):
        result = digest(path, *args, **kwargs)
        if path == root and when in {"after_digest", "replace_same_bytes"} and not injected:
            if when == "replace_same_bytes":
                original = root / "pet.json"
                late.write_bytes(original.read_bytes())
                late.replace(original)
            else:
                late.write_bytes(b"late user data")
            injected.append(when)
        return result

    def after_empty(path):
        yield from iterdir(path)
        if path == root and when.endswith("_empty") and not injected:
            assert not list(iterdir(path))
            late.write_bytes(b"late user data")
            injected.append(when)

    monkeypatch.setattr(archive, "pack_content_digest", after_digest)
    monkeypatch.setattr(Path, "iterdir", after_empty)
    if root == journal.retirement:
        transaction.commit()
    else:
        assert transaction.rollback()
    qtbot.waitUntil(lambda: not _pack_swap_busy(target))
    assert injected == [when] and journal.path.is_file()
    if when == "replace_same_bytes":
        assert (root / "pet.json").is_file()
    else:
        assert late.read_bytes() == b"late user data"
    assert (target / "pet.json").is_file()


@pytest.mark.parametrize("fault", ["copy", "legacy_copy", "sealed", "partial"])
def test_v03_rejected_preservation_is_restartable(qtbot, tmp_path, monkeypatch, fault):
    target = _install_test_pet(tmp_path / "pets", "alpha", "Previous")
    original = target.stat()
    staged = _install_test_pet(tmp_path / "stage", "alpha", "Rejected")
    transaction = _swap_pack(target, staged)
    journal = transaction._journal
    transaction.prepare_commit()
    private = b"added while visible"
    (target / "zzz-user").write_bytes(private)
    copy = _predecessor.shutil.copyfileobj
    write = archive.write_pack_record
    retire = _predecessor.retire_verified_file
    interrupted = []

    def interrupt_copy(reader, writer, *args):
        if fault in ("copy", "legacy_copy"):
            writer.write(b"incomplete")
            interrupted.append(Path(writer.name))
            raise OSError("copy interrupted")
        copy(reader, writer, *args)

    def interrupt_publish(path, payload):
        if fault == "sealed" and payload.get("rejected_phase") == "retiring":
            interrupted.append(path)
            raise OSError("crash before journal publication")
        write(path, payload)

    def interrupt_file(source, *args):
        retire(source, *args)
        if fault == "partial" and source == journal.rejected / "pet.json":
            interrupted.append(source)
            raise OSError("partial retirement")

    with monkeypatch.context() as patch:
        patch.setattr(_predecessor.shutil, "copyfileobj", interrupt_copy)
        patch.setattr(archive, "write_pack_record", interrupt_publish)
        patch.setattr(_predecessor, "retire_verified_file", interrupt_file)
        assert transaction.rollback()
        qtbot.waitUntil(lambda: not _pack_swap_busy(target))

    assert len(interrupted) == 1 and journal.path.is_file()
    record = archive.read_pack_record(journal.path)
    assert record["phase"] == "rolled_back"
    assert record["rejected_phase"] == ("retiring" if fault == "partial" else "copying")
    first = Path(record["rejected_proof"]["backup"])
    assert os.path.samestat(target.stat(), original)
    assert (journal.rejected / "zzz-user").read_bytes() == private
    if fault == "legacy_copy":
        # Older rollback writers left a partial vault at the deterministic
        # location, with no copy state at all in the journal.
        record.pop("rejected_phase")
        record.pop("rejected_proof")
        archive.write_pack_record(journal.path, record)
    if fault == "sealed":
        forged = {**record["rejected_proof"], "backup": str(tmp_path / "foreign")}
        archive.write_pack_record(journal.path, {**record, "rejected_proof": forged})
        assert cleanup_previous_packs(target.parent) == {target}
        assert (journal.rejected / "zzz-user").read_bytes() == private
        archive.write_pack_record(journal.path, record)
    if fault == "partial":
        assert not interrupted[0].exists()
        backup = first / "original" / "zzz-user"
        backup.write_bytes(b"damaged")
        assert cleanup_previous_packs(target.parent) == {target}
        assert (journal.rejected / "zzz-user").read_bytes() == private
        backup.write_bytes(private)
    if fault not in ("copy", "legacy_copy"):
        monkeypatch.setattr(_predecessor.shutil, "copyfileobj", lambda *_: pytest.fail("recopied sealed backup"))
    assert not cleanup_previous_packs(target.parent)
    assert not cleanup_previous_packs(target.parent)
    assert not journal.path.exists() and not journal.rejected.exists()
    assert os.path.samestat(target.stat(), original)
    saved, = first.parent.glob("*/original/zzz-user")
    assert saved.read_bytes() == private
    manifest = json.loads((saved.parent.parent / "manifest.json").read_bytes())
    assert manifest["inventory"]["zzz-user"] == hashlib.sha256(private).hexdigest()
    if fault in ("copy", "legacy_copy"):
        assert interrupted[0].read_bytes() == b"incomplete" and saved.parent.parent != first
    else:
        assert saved.parent.parent == first
