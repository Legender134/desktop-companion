"""Tests for custom install path and custom pet pack storage (settings, migration, rollback, fallback, Hub UI)."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import threading
import time

import pytest
from PySide6.QtWidgets import QLabel, QPushButton

from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.hd_pack_service import HdPackController
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.pet_store_service import PetStoreController
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings, CURRENT_SCHEMA_VERSION, PetOverrides, SettingsStore
from shiyi_desktop_pet.storage_service import (
    StorageMigrationController,
    format_storage_size,
    measure_storage_usage,
    resolve_pack_storage,
    validate_target_storage_dir,
)


def _copy_bundled_shiyi(dest_pack: Path, *, pet_id: str | None = None) -> Path:
    src = resource_root() / "pets" / "shiyi"
    shutil.copytree(src, dest_pack)
    if pet_id and pet_id != "shiyi":
        manifest = dest_pack / "pet.json"
        text = manifest.read_text(encoding="utf-8").replace('"id": "shiyi"', f'"id": "{pet_id}"')
        manifest.write_text(text, encoding="utf-8")
    return dest_pack


def _spin_until(qapp, predicate, *, timeout_sec: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("timed out waiting for async storage migration")


def test_installer_enables_custom_install_dir_and_protects_custom_storage(repo_root: Path):
    iss = (repo_root / "packaging" / "installer.iss").read_text(encoding="utf-8")
    assert "DisableDirPage=no" in iss
    assert "DisableWelcomePage=no" in iss
    assert "UsePreviousAppDir=yes" in iss
    assert "pack_storage_dir" in iss
    assert "PathsOverlap(InstallDir, CustomStorageDir)" in iss


def test_settings_pack_storage_dir_round_trip_and_schema9_compat(tmp_path: Path):
    store = SettingsStore(tmp_path / "settings.ini")
    store.path.write_text("[settings]\nschema_version=9\npet_id=shiyi\n", encoding="utf-8")
    loaded_v9 = store.load()
    assert loaded_v9.schema_version == CURRENT_SCHEMA_VERSION
    assert loaded_v9.pack_storage_dir == ""

    custom = str((tmp_path / "CustomData").resolve())
    saved = replace(loaded_v9, pack_storage_dir=custom)
    store.save(saved)
    reloaded = store.load()
    assert reloaded.pack_storage_dir == custom


def test_resolve_pack_storage_falls_back_gracefully_for_offline_drive(tmp_path: Path):
    default_root = tmp_path / "default_roaming"
    default_root.mkdir()
    offline_path = r"Q:\UnpluggedDrive\DesktopCompanionData"
    res = resolve_pack_storage(offline_path, default_root)
    assert res.active_root == default_root.resolve()
    assert res.is_custom is False
    assert res.configured_dir == offline_path
    assert "不可用" in res.fallback_reason or "回退" in res.fallback_reason


def test_validate_target_storage_dir_rejects_overlap_and_same_dir(tmp_path: Path):
    current = tmp_path / "cur"
    current.mkdir()
    child = current / "nested"
    child.mkdir()
    forbidden = tmp_path / "install_app"
    forbidden.mkdir()

    with pytest.raises(ValueError, match="相同"):
        validate_target_storage_dir(current, current)
    with pytest.raises(ValueError, match="子目录或父目录"):
        validate_target_storage_dir(child, current)
    with pytest.raises(ValueError, match="子目录或父目录"):
        validate_target_storage_dir(tmp_path, current)
    with pytest.raises(ValueError, match="重叠"):
        validate_target_storage_dir(forbidden / "sub", current, forbidden_roots=(forbidden,))

    good = tmp_path / "good_target"
    assert validate_target_storage_dir(good, current, forbidden_roots=(forbidden,)) == good.resolve()


def test_measure_storage_usage_and_formatting(tmp_path: Path):
    root = tmp_path / "storage"
    _copy_bundled_shiyi(root / "pets" / "customPet", pet_id="customPet")
    _copy_bundled_shiyi(root / "hd-packs" / "customPet", pet_id="customPet")
    usage = measure_storage_usage(root)
    assert usage.pack_count == 2
    assert usage.standard_bytes > 0
    assert usage.hd_bytes > 0
    assert usage.uhd_bytes == 0
    assert usage.total_bytes == usage.standard_bytes + usage.hd_bytes
    assert format_storage_size(0) == "0 B"
    assert format_storage_size(2 * 1024**3).endswith("GB")


def _make_wallpaper_cache(root: Path, catalog: bytes, image: bytes) -> tuple[Path, Path]:
    cache = root / "wallpapers"
    index = cache / "catalog.json"
    bitmap = cache / "objects" / f"{hashlib.sha256(image).hexdigest()}.png"
    bitmap.parent.mkdir(parents=True, exist_ok=True)
    index.write_bytes(catalog)
    bitmap.write_bytes(image)
    return index, bitmap


def test_wallpaper_only_cache_migration_merges_destination_objects(qapp, tmp_path: Path):
    source, target = tmp_path / "source", tmp_path / "target"
    catalog, image = b'{"catalog":"source"}', b"fake image bytes"
    source_index, source_object = _make_wallpaper_cache(source, catalog, image)
    target_index, target_object = _make_wallpaper_cache(target, b"old catalog", b"other fake image")
    unrelated = source_index.parent / "notes.txt"
    unrelated.write_text("local artifact", encoding="utf-8")
    usage = measure_storage_usage(source)
    assert usage.wallpaper_bytes == usage.total_bytes == len(catalog) + len(image)
    assert usage.pack_count == 0
    assert resolve_pack_storage("", source).wallpapers_root == source_index.parent

    observed = []

    def commit(old, new, migrate, packs, staging):
        assert (old, new, migrate, packs) == (source, target, True, [])
        assert staging is not None
        observed.append((target_index.read_bytes(), (target_object.parent / source_object.name).read_bytes()))

    controller = StorageMigrationController(commit_callback=commit)
    assert controller.start_switch(source, target, migrate_existing=True)
    _spin_until(qapp, lambda: controller.state.phase in {"done", "error"})
    assert controller.state.phase == "done"
    assert observed == [(catalog, image)]
    assert not source_index.exists()
    assert not source_object.exists()
    assert unrelated.read_text(encoding="utf-8") == "local artifact"
    assert target_object.read_bytes() == b"other fake image"


@pytest.mark.parametrize("edit_index", [False, True])
def test_wallpaper_cache_migration_rolls_back_index_and_objects(qapp, tmp_path: Path, edit_index):
    source, target = tmp_path / "source", tmp_path / "target"
    source_index, source_object = _make_wallpaper_cache(source, b"new catalog", b"new bytes")
    target_index, old_object = _make_wallpaper_cache(target, b"old catalog", b"previous bytes")
    installed_object = old_object.parent / source_object.name
    installed_object.write_bytes(b"old unusable copy under the new object name")

    def commit(*args):
        assert target_index.read_bytes() == b"new catalog"
        assert installed_object.read_bytes() == b"new bytes"
        if edit_index:
            with target_index.open("r+b") as stream:
                stream.write(b"locally edited catalog")
        raise OSError("injected wallpaper rebind failure")

    rollback = []
    controller = StorageMigrationController(commit_callback=commit, rollback_callback=lambda: rollback.append(True))
    assert controller.start_switch(source, target, migrate_existing=True)
    _spin_until(qapp, lambda: controller.state.phase == "error")
    assert "injected wallpaper rebind failure" in controller.state.message
    assert rollback == [True]
    assert target_index.read_bytes() == b"old catalog"
    assert old_object.read_bytes() == b"previous bytes"
    assert installed_object.read_bytes() == b"old unusable copy under the new object name"
    assert source_index.read_bytes() == b"new catalog"
    assert source_object.read_bytes() == b"new bytes"
    if edit_index:
        rejected, = target.glob(".migrate-rejected-*/wallpapers/catalog.json")
        assert rejected.read_bytes() == b"locally edited catalog"
    _spin_until(qapp, lambda: not list(target.glob(".migrate-staging-*")))


def test_wallpaper_cache_migration_rejects_corrupt_object(qapp, tmp_path: Path):
    source, target = tmp_path / "source", tmp_path / "target"
    source_index, source_object = _make_wallpaper_cache(source, b"original catalog", b"good")
    source_object.write_bytes(b"evil")
    target_index, _ = _make_wallpaper_cache(target, b"target catalog", b"other bytes")
    commits = []
    controller = StorageMigrationController(commit_callback=lambda *args: commits.append(args))
    assert controller.start_switch(source, target, migrate_existing=True)
    _spin_until(qapp, lambda: controller.state.phase == "error")
    assert "摘要不一致" in controller.state.message
    assert commits == []
    assert target_index.read_bytes() == b"target catalog"
    assert source_index.read_bytes() == b"original catalog"
    assert source_object.read_bytes() == b"evil"
    assert not list(target.glob(".migrate-staging-*"))


def test_storage_validation_distinguishes_full_from_unknown_disk(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    monkeypatch.setattr(shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(100, 100, 0))
    with pytest.raises(ValueError, match="当前可用 0 B"):
        validate_target_storage_dir(target, source, required_bytes=1)

    def inaccessible(path):
        raise OSError("disk usage unavailable")

    monkeypatch.setattr(shutil, "disk_usage", inaccessible)
    assert validate_target_storage_dir(target, source, required_bytes=1) == target.resolve()


def test_migration_second_rename_failure_restores_all_target_packs(qapp, tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    staging = target / ".migrate-staging-test"
    packs = []
    for pet_id in ("first", "second"):
        old = source / "pets" / pet_id
        packs.append(("pets", pet_id, old))
        for pack, marker in ((old, "source"), (staging / "pets" / pet_id, "new"),
                             (target / "pets" / pet_id, "original target")):
            pack.mkdir(parents=True)
            (pack / "pet.json").write_text(marker, encoding="utf-8")

    original_rename = Path.rename
    def fail_second_swap(path, destination):
        if path == staging / "pets" / "second":
            raise OSError("injected second rename failure")
        return original_rename(path, destination)

    def unexpected_commit(*args):
        pytest.fail("Commit ran after a failed directory swap")

    monkeypatch.setattr(Path, "rename", fail_second_swap)
    controller = StorageMigrationController(commit_callback=unexpected_commit)
    controller._finalize_commit(source, target, True, packs, staging)
    assert controller.state.phase == "error"
    for _, pet_id, old in packs:
        assert (old / "pet.json").read_text(encoding="utf-8") == "source"
        assert (target / "pets" / pet_id / "pet.json").read_text(encoding="utf-8") == "original target"
    assert not list((target / "pets").glob(".previous-*"))
    _spin_until(qapp, lambda: not staging.exists())


def _migration_collision(root: Path, relative: str, manifest: str, content: bytes) -> Path:
    pack = root / relative
    (pack / "nested" / "empty").mkdir(parents=True)
    (pack / manifest).write_bytes(b"{}")
    (pack / "nested" / "asset").write_bytes(content)
    return pack


def test_v01_migration_preserves_conflicting_packs_and_wallpaper_index(qtbot, tmp_path, monkeypatch):
    from shiyi_desktop_pet import storage_service

    source, target = tmp_path / "source", tmp_path / "target"
    expected = {}
    for relative, manifest in (
        ("pets/alpha", "pet.json"),
        ("hd-packs/alpha", "pet.json"),
        ("uhd-packs/alpha", "pet.json"),
        ("addon-packs/alpha/skin", "addon.json"),
        ("music-packs/tracks", "music_catalog.json"),
    ):
        label = relative.encode()
        _migration_collision(source, relative, manifest, b"new:" + label)
        old = _migration_collision(target, relative, manifest, b"old:" + label)
        (old / "local.txt").write_bytes(b"custom:" + label)
        expected[relative] = hashlib.sha256((old / "nested" / "asset").read_bytes()).hexdigest()
    _make_wallpaper_cache(source, b"new catalog", b"source image")
    _, unrelated_object = _make_wallpaper_cache(target, b"old catalog", b"unrelated target image")
    unrelated = target / "independent.txt"
    unrelated.write_bytes(b"independent file")

    worker_calls = []

    def off_gui(operation):
        def observed(*args, **kwargs):
            worker_calls.append(threading.current_thread())
            return operation(*args, **kwargs)

        return observed

    for name in ("prepare_predecessor", "verify_predecessor"):
        monkeypatch.setattr(storage_service, name, off_gui(getattr(storage_service, name)))

    controller = StorageMigrationController(commit_callback=lambda *args: None)
    with qtbot.waitSignal(controller.migrationCompleted, timeout=5000) as result:
        assert controller.start_switch(source, target, migrate_existing=True)
    assert result.args[0], result.args[1]
    assert worker_calls and all(thread is not threading.main_thread() for thread in worker_calls)
    assert not list(target.glob(".migrate-staging-*"))
    preserved = target / ".desktop-companion-preserved"
    for relative, digest in expected.items():
        assert (target / relative / "nested" / "asset").read_bytes() == b"new:" + relative.encode()
        record, = (path for path in preserved.rglob("manifest.json")
                   if json.loads(path.read_bytes())["original"] == str(target / relative))
        evidence = json.loads(record.read_bytes())
        assert evidence["verified"] and evidence["inventory"]["nested/asset"] == digest
        original = record.parent / "original" / "nested" / "asset"
        assert hashlib.sha256(original.read_bytes()).hexdigest() == digest
        assert (original.parent / "empty").is_dir()
        assert (original.parent.parent / "local.txt").read_bytes() == b"custom:" + relative.encode()
    assert any(path.read_bytes() == b"old catalog" for path in preserved.rglob("*") if path.is_file())
    assert unrelated.read_bytes() == b"independent file"
    assert unrelated_object.read_bytes() == b"unrelated target image"


def test_v02_migration_without_storage_for_preservation_does_not_swap(qtbot, tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    new = _migration_collision(source, "pets/alpha", "pet.json", b"new")
    old = _migration_collision(target, "pets/alpha", "pet.json", b"old")
    monkeypatch.setattr(shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(1, 1, 0))
    controller = StorageMigrationController(commit_callback=lambda *args: None)
    with qtbot.waitSignal(controller.migrationCompleted, timeout=5000) as result:
        assert controller.start_switch(source, target, migrate_existing=True)
    assert not result.args[0]
    assert (new / "nested" / "asset").read_bytes() == b"new"
    assert (old / "nested" / "asset").read_bytes() == b"old"
    assert not list(target.glob(".migrate-staging-*"))


@pytest.mark.parametrize("fault", ["unreadable", "bad-copy", "vault-changed", "target-edited", "target-replaced"])
def test_v02_migration_refuses_unverified_predecessor(qtbot, tmp_path, monkeypatch, fault):
    source, target = tmp_path / "source", tmp_path / "target"
    new = _migration_collision(source, "pets/alpha", "pet.json", b"new")
    old = _migration_collision(target, "pets/alpha", "pet.json", b"old")
    original = old / "nested" / "asset"
    moved_to = target / "user-moved-pack"
    called = []
    real_open = Path.open
    real_copy = shutil.copyfileobj

    def fail_read(path, *args, **kwargs):
        if path == original:
            raise PermissionError("injected failure reading target")
        return real_open(path, *args, **kwargs)

    def mismatching_copy(reader, writer, length):
        if Path(reader.name) == original:
            writer.write(b"bad")
        else:
            real_copy(reader, writer, length)

    if fault == "unreadable":
        monkeypatch.setattr(Path, "open", fail_read)
    elif fault == "bad-copy":
        monkeypatch.setattr(shutil, "copyfileobj", mismatching_copy)

    def on_release(*_):
        if fault == "vault-changed":
            archived, = (target / ".desktop-companion-preserved").rglob("asset")
            archived.write_bytes(b"bad")
        elif fault == "target-edited":
            old_time = original.stat()
            original.write_bytes(b"rev")
            os.utime(original, ns=(old_time.st_atime_ns, old_time.st_mtime_ns))
        elif fault == "target-replaced":
            old.rename(moved_to)
            _migration_collision(target, "pets/alpha", "pet.json", b"replaced")
        return ()

    controller = StorageMigrationController(
        commit_callback=lambda *args: called.append(args), prepare_callback=on_release,
    )
    with qtbot.waitSignal(controller.migrationCompleted, timeout=5000) as result:
        assert controller.start_switch(source, target, migrate_existing=True)
    assert not result.args[0]
    assert called == []
    assert (new / "nested" / "asset").read_bytes() == b"new"
    expected = {"target-edited": b"rev", "target-replaced": b"replaced"}.get(fault, b"old")
    with real_open(original, "rb") as stream:
        assert stream.read() == expected
    if fault == "target-replaced":
        assert (moved_to / "nested" / "asset").read_bytes() == b"old"


@pytest.mark.parametrize("location", ["predecessor", "container"])
def test_v01_migration_leaves_late_backup_changes_recoverable_after_commit(qtbot, tmp_path, location):
    source, target = tmp_path / "source", tmp_path / "target"
    _migration_collision(source, "pets/alpha", "pet.json", b"new")
    _migration_collision(target, "pets/alpha", "pet.json", b"old")
    late_files = []

    def commit(_source, _target, _migrate, _packs, staging):
        container = staging / ".destination-backups"
        if location == "predecessor":
            container /= "pets/alpha"
        late = container / "late.txt"
        late.write_bytes(b"created after swap")
        late_files.append(late)

    controller = StorageMigrationController(commit_callback=commit)
    with qtbot.waitSignal(controller.migrationCompleted, timeout=5000) as result:
        assert controller.start_switch(source, target, migrate_existing=True)
    assert result.args[0] and "已保留" in result.args[1]
    assert (target / "pets" / "alpha" / "nested" / "asset").read_bytes() == b"new"
    late, = late_files
    assert late.read_bytes() == b"created after swap"
    if location == "predecessor":
        assert (late.parent / "nested" / "asset").read_bytes() == b"old"


def test_v04_migration_rolls_back_when_second_rename_raises_after_moving(qtbot, tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    for relative in ("pets/first", "pets/second"):
        _migration_collision(source, relative, "pet.json", b"source")
        _migration_collision(target, relative, "pet.json", b"destination")

    original_rename = Path.rename
    moved = []

    def rename(path, destination):
        result = original_rename(path, destination)
        if path.parent.parent.name.startswith(".migrate-staging-") and path.name == "second":
            moved.append(result)
            raise OSError("failure after second pack rename")
        return result

    monkeypatch.setattr(Path, "rename", rename)
    controller = StorageMigrationController(commit_callback=lambda *args: None)
    with qtbot.waitSignal(controller.migrationCompleted, timeout=5000) as result:
        assert controller.start_switch(source, target, migrate_existing=True)
    assert not result.args[0]
    assert moved == [target / "pets" / "second"]
    for relative in ("pets/first", "pets/second"):
        assert (source / relative / "nested" / "asset").read_bytes() == b"source"
        assert (target / relative / "nested" / "asset").read_bytes() == b"destination"


@pytest.mark.parametrize("when", ["before-restore", "after-restore"])
def test_v04_migration_reports_rollback_backup_substitution(qtbot, tmp_path, monkeypatch, when):
    source, target = tmp_path / "source", tmp_path / "target"
    new = _migration_collision(source, "pets/alpha", "pet.json", b"new")
    old = _migration_collision(target, "pets/alpha", "pet.json", b"old")
    saved = target / "displaced-original"
    paths = []
    original_rename = Path.rename

    def substitute(path):
        original_rename(path, saved)
        path.mkdir()
        (path / "foreign.txt").write_bytes(b"foreign object")
        paths.append(path)

    def rename(path, destination):
        result = original_rename(path, destination)
        if when == "after-restore" and ".destination-backups" in path.parts and destination == old:
            substitute(destination)
        return result

    def commit(_source, _target, _migrate, _packs, staging):
        if when == "before-restore":
            substitute(staging / ".destination-backups" / "pets" / "alpha")
        raise OSError("injected rebind failure")

    monkeypatch.setattr(Path, "rename", rename)
    controller = StorageMigrationController(commit_callback=commit)
    with qtbot.waitSignal(controller.migrationCompleted, timeout=5000) as result:
        assert controller.start_switch(source, target, migrate_existing=True)
    assert not result.args[0] and "部分目标目录未能回滚" in result.args[1]
    assert (saved / "nested" / "asset").read_bytes() == b"old"
    assert (new / "nested" / "asset").read_bytes() == b"new"
    assert (paths[0] / "foreign.txt").read_bytes() == b"foreign object"
    if when == "before-restore":
        assert (old / "nested" / "asset").read_bytes() == b"new"


@pytest.mark.parametrize("parent", ["nested", "."])
def test_v04_migration_rollback_preserves_late_file_in_active_candidate(qtbot, tmp_path, parent):
    source, target = tmp_path / "source", tmp_path / "target"
    new = _migration_collision(source, "pets/alpha", "pet.json", b"new")
    old = _migration_collision(target, "pets/alpha", "pet.json", b"old")

    def commit(*_):
        before = old.stat()
        (old / parent / "late-candidate.txt").write_bytes(b"created during rebind")
        if parent == ".":
            # Guarantee a distinct root mtime even on coarse timestamp filesystems.
            os.utime(old, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
        raise OSError("injected rebind failure")

    controller = StorageMigrationController(commit_callback=commit)
    with qtbot.waitSignal(controller.migrationCompleted, timeout=5000) as result:
        assert controller.start_switch(source, target, migrate_existing=True)
    assert not result.args[0] and "已自动回滚" in result.args[1]
    qtbot.waitUntil(lambda: not list(target.glob(".migrate-staging-*")))
    assert (old / "nested" / "asset").read_bytes() == b"old"
    assert (new / "nested" / "asset").read_bytes() == b"new"
    rejected, = target.glob(".migrate-rejected-*/pets/alpha")
    assert (rejected / "nested" / "asset").read_bytes() == b"new"
    surviving, = target.rglob("late-candidate.txt")
    assert surviving == rejected / parent / "late-candidate.txt"
    assert surviving.read_bytes() == b"created during rebind"


@pytest.mark.parametrize("when", ["before-quarantine", "after-quarantine"])
def test_migration_rollback_refuses_candidate_substitution(qtbot, tmp_path, monkeypatch, when):
    source, target = tmp_path / "source", tmp_path / "target"
    _migration_collision(source, "pets/alpha", "pet.json", b"new")
    active = _migration_collision(target, "pets/alpha", "pet.json", b"old")
    displaced = target / "displaced-candidate"
    replacements = []
    original_rename = Path.rename

    def substitute(path):
        original_rename(path, displaced)
        path.mkdir()
        (path / "foreign.txt").write_bytes(b"foreign object")
        replacements.append(path)

    def rename(path, destination):
        result = original_rename(path, destination)
        if when == "after-quarantine" and path == active and any(
            part.startswith(".migrate-rejected-") for part in destination.parts
        ):
            substitute(destination)
        return result

    def commit(*_):
        if when == "before-quarantine":
            substitute(active)
        raise OSError("injected rebind failure")

    monkeypatch.setattr(Path, "rename", rename)
    controller = StorageMigrationController(commit_callback=commit)
    with qtbot.waitSignal(controller.migrationCompleted, timeout=5000) as result:
        assert controller.start_switch(source, target, migrate_existing=True)
    assert not result.args[0] and "部分目标目录未能回滚" in result.args[1]
    preserved, = target.glob(".migrate-staging-*/.destination-backups/pets/alpha/nested/asset")
    replacement, = replacements
    assert preserved.read_bytes() == b"old"
    assert (displaced / "nested" / "asset").read_bytes() == b"new"
    assert (replacement / "foreign.txt").read_bytes() == b"foreign object"


@pytest.mark.parametrize("failure", ["commit", "before-rename", "after-rename"])
def test_migration_rollback_preserves_late_files_in_staging_and_backup_container(
    qtbot, tmp_path, monkeypatch, caplog, failure,
):
    source, target = tmp_path / "source", tmp_path / "target"
    for relative in ("pets/first", "pets/second"):
        _migration_collision(source, relative, "pet.json", b"source")
        _migration_collision(target, relative, "pet.json", b"destination")
    late = {}
    cleanup_finished = threading.Event()
    real_thread = threading.Thread
    real_rename = Path.rename

    class MigrationThread(real_thread):
        def run(self):
            try:
                super().run()
            finally:
                if self.name == "DesktopCompanionStorageCleanup":
                    cleanup_finished.set()

    def add_independent_files(staging):
        for folder in (staging, staging / ".destination-backups" / "pets"):
            path = folder / "late.txt"
            data = f"independent data in {folder.name}".encode()
            path.write_bytes(data)
            late[path] = data

    def commit(_source, _target, _migrate, _packs, staging):
        assert failure == "commit"
        add_independent_files(staging)
        raise OSError("injected commit failure")

    def rename(path, destination):
        staging = path.parent.parent
        if path.name != "second" or not staging.name.startswith(".migrate-staging-"):
            return real_rename(path, destination)
        assert failure != "commit"
        if failure == "after-rename":
            real_rename(path, destination)
        add_independent_files(staging)
        raise OSError("injected second candidate rename failure")

    monkeypatch.setattr(threading, "Thread", MigrationThread)
    if failure != "commit":
        monkeypatch.setattr(Path, "rename", rename)
    controller = StorageMigrationController(commit_callback=commit)
    with qtbot.waitSignal(controller.migrationCompleted, timeout=5000) as result:
        assert controller.start_switch(source, target, migrate_existing=True)
    assert not result.args[0] and "已自动回滚" in result.args[1]
    qtbot.waitUntil(cleanup_finished.is_set)
    assert len(late) == 2
    for path, data in late.items():
        assert path.read_bytes() == data
    staging, = target.glob(".migrate-staging-*")
    assert {path for path in staging.rglob("*") if path.is_file()} == late.keys()
    assert "Kept migration staging directory" in caplog.text
    for relative in ("pets/first", "pets/second"):
        assert (source / relative / "nested" / "asset").read_bytes() == b"source"
        assert (target / relative / "nested" / "asset").read_bytes() == b"destination"


def test_migration_rollback_retains_file_inserted_at_container_removal(qtbot, tmp_path, monkeypatch, caplog):
    source, target = tmp_path / "source", tmp_path / "target"
    _migration_collision(source, "pets/alpha", "pet.json", b"new")
    previous = _migration_collision(target, "pets/alpha", "pet.json", b"old")
    injection = threading.Event()
    retained = []
    real_rmdir = Path.rmdir

    def rmdir(path):
        if path.name == ".destination-backups":
            assert not list(path.iterdir())
            late = path / "late.txt"
            late.write_bytes(b"written as the container is removed")
            retained.append(late)
            try:
                return real_rmdir(path)
            finally:
                injection.set()
        return real_rmdir(path)

    def commit(*_):
        raise OSError("injected commit failure")

    monkeypatch.setattr(Path, "rmdir", rmdir)
    controller = StorageMigrationController(commit_callback=commit)
    with qtbot.waitSignal(controller.migrationCompleted, timeout=5000) as result:
        assert controller.start_switch(source, target, migrate_existing=True)
    assert not result.args[0] and "已自动回滚" in result.args[1]
    qtbot.waitUntil(injection.is_set)
    qtbot.waitUntil(lambda: "Kept migration staging directory" in caplog.text)
    assert (previous / "nested" / "asset").read_bytes() == b"old"
    assert retained[0].read_bytes() == b"written as the container is removed"


@pytest.mark.skipif(os.name != "nt", reason="Windows named data streams")
@pytest.mark.parametrize("kind", ["file", "directory"])
@pytest.mark.parametrize("when", ["inventory", "cleanup"])
def test_v01_migration_keeps_named_streams(qtbot, tmp_path, kind, when):
    source, target = tmp_path / "source", tmp_path / "target"
    pack = _migration_collision(source, "pets/alpha", "pet.json", b"source")
    path = pack / "nested"
    if kind == "file":
        path /= "asset"
    stream = Path(f"{path}:dc-test")
    raw = b"unique named-stream user bytes"

    def write_stream():
        stream.write_bytes(raw)

    if when == "inventory":
        write_stream()
    controller = StorageMigrationController(commit_callback=lambda *_: write_stream() if when == "cleanup" else None)
    with qtbot.waitSignal(controller.migrationCompleted, timeout=5000) as result:
        assert controller.start_switch(source, target, migrate_existing=True)
    assert result.args[0] is (when == "cleanup")
    assert stream.read_bytes() == raw


def _make_fake_startup():
    class _Startup:
        def is_enabled(self) -> bool:
            return False

        def set_enabled(self, enabled: bool) -> None:
            del enabled

    return _Startup()


def _make_fake_hook():
    from PySide6.QtCore import QObject, Signal

    class _Hook(QObject):
        digit_pressed = Signal(int)
        hook_failed = Signal(object)

        def __init__(self, hit_test, *, enabled=True):
            super().__init__()
            del hit_test, enabled

        def start(self):
            pass

        def stop(self):
            pass

        def set_enabled(self, enabled: bool):
            del enabled

    return _Hook


def _make_fake_tray():
    class _Tray:
        def __init__(self, window, menu_controller):
            del window, menu_controller
            self.messages: list[tuple[str, str]] = []

        def show(self):
            pass

        def hide(self):
            pass

        def set_companion_icon(self, icon, title):
            del icon, title

        def show_message(self, title: str, message: str):
            self.messages.append((title, message))

    return _Tray


def test_live_storage_migration_and_rollback_and_offline_startup(
    tmp_path: Path, qapp, monkeypatch: pytest.MonkeyPatch
):
    roaming = tmp_path / "AppData" / "Roaming"
    local = tmp_path / "AppData" / "Local"
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("LOCALAPPDATA", str(local))

    default_root = roaming / "DesktopCompanion"
    default_root.mkdir(parents=True)
    _copy_bundled_shiyi(default_root / "pets" / "cloudPet", pet_id="cloudPet")
    _copy_bundled_shiyi(default_root / "hd-packs" / "cloudPet", pet_id="cloudPet")
    image = b"cached image"
    wallpaper_index, wallpaper_object = _make_wallpaper_cache(default_root, b'{"test_cache":true}', image)
    wallpaper_rel_path = wallpaper_object.relative_to(default_root)

    store = SettingsStore(default_root / "settings.ini")
    store.save(
        AppSettings(
            pet_id="cloudPet",
            hd_pack_pets=frozenset({"cloudPet"}),
            pet_overrides={"cloudPet": PetOverrides(action_weights={"jumping": 88})},
        )
    )

    app = DesktopPetApplication(
        qapp,
        settings_store=store,
        startup_manager=_make_fake_startup(),
        hook_factory=_make_fake_hook(),
        tray_factory=_make_fake_tray(),
        auto_check_updates=False,
    )
    try:
        assert app.catalog.pet_id == "cloudPet"
        assert app.active_storage_root().resolve() == default_root.resolve()
        assert app.storage_usage().pack_count == 2

        # 1) Live migrate to a custom directory
        custom_dir = tmp_path / "D_Drive" / "MyPets"
        results: list[tuple[bool, str]] = []
        app.storage_migration.migrationCompleted.connect(lambda ok, msg: results.append((ok, msg)))
        for busy_property in ("download_busy", "catalog_busy"):
            with monkeypatch.context() as download_patch:
                download_patch.setattr(type(app.wallpapers), busy_property, property(lambda self: True))
                with pytest.raises(ValueError, match="正在下载"):
                    app.switch_pack_storage(custom_dir, migrate_existing=True)
                assert not app.storage_migration.start_switch(default_root, custom_dir, migrate_existing=True)

        cleanup_started = threading.Event()
        allow_cleanup = threading.Event()
        from shiyi_desktop_pet import storage_service
        original_retire = storage_service.retire_verified_file
        def observe_cleanup(path, *args, **kwargs):
            if path == default_root / "pets" / "cloudPet" / "pet.json":
                assert threading.current_thread() is not threading.main_thread()
                cleanup_started.set()
                allow_cleanup.wait(5)
            return original_retire(path, *args, **kwargs)

        with monkeypatch.context() as cleanup_patch:
            cleanup_patch.setattr(storage_service, "retire_verified_file", observe_cleanup)
            try:
                assert app.switch_pack_storage(custom_dir, migrate_existing=True)
                _spin_until(qapp, cleanup_started.is_set)
                assert app.storage_migration.state.phase == "cleaning"
                assert not app.wallpapers.start_download("songyu", tmp_path / "wallpaper.png")
                assert not app.wallpapers.refresh_catalog()
            finally:
                allow_cleanup.set()
            _spin_until(qapp, lambda: len(results) == 1)
        assert results[0][0] is True

        # Settings.ini stays in APPDATA with pack_storage_dir pointing to custom_dir
        assert store.path == default_root / "settings.ini"
        assert store.load().pack_storage_dir == str(custom_dir.resolve())
        assert (custom_dir / "pets" / "cloudPet" / "pet.json").is_file()
        assert (custom_dir / "hd-packs" / "cloudPet" / "pet.json").is_file()
        assert not (default_root / "pets" / "cloudPet").exists()
        assert not (default_root / "hd-packs" / "cloudPet").exists()
        assert app.catalog.pet_id == "cloudPet"
        assert app.pet_registry.user_root == custom_dir.resolve() / "pets"
        assert app.hd_packs.hd_root == custom_dir.resolve() / "hd-packs"
        assert app.pet_store.uhd_root == custom_dir.resolve() / "uhd-packs"
        assert app.wallpaper_catalog.storage_root == custom_dir.resolve()
        assert (custom_dir / wallpaper_rel_path).read_bytes() == image
        assert not wallpaper_index.exists()
        assert not wallpaper_object.exists()

        # 2) Hub DisplayPage shows the storage card, path, usage, and buttons
        hub = app.ui.open_hub("display")
        qapp.processEvents()
        path_lbl = hub.page.findChild(QLabel, "storagePathLabel")
        usage_lbl = hub.page.findChild(QLabel, "storageUsageLabel")
        reset_btn = hub.page.findChild(QPushButton, "resetStorageDir")
        assert path_lbl is not None and str(custom_dir.resolve()) in path_lbl.text()
        assert usage_lbl is not None
        _spin_until(qapp, lambda: "共 2 个资源包" in usage_lbl.text())
        assert reset_btn is not None and reset_btn.isEnabled()

        # 3) Rollback safety: if commit fails, old packs and settings stay 100% intact
        bad_dir = tmp_path / "E_Drive" / "BadCommit"
        orig_commit = app.storage_migration._commit_callback

        def _failing_commit(*args):
            app._storage_resolution = replace(app._storage_resolution, active_root=bad_dir.resolve())
            app.wallpapers.set_storage_root(bad_dir)
            raise OSError("simulated disk write failure during commit")

        app.storage_migration._commit_callback = _failing_commit
        try:
            assert app.switch_pack_storage(bad_dir, migrate_existing=True)
            _spin_until(qapp, lambda: len(results) == 2)
            assert results[1][0] is False
            assert "回滚" in results[1][1]
            # Old custom_dir packs are completely intact!
            assert (custom_dir / "pets" / "cloudPet" / "pet.json").is_file()
            assert (custom_dir / "hd-packs" / "cloudPet" / "pet.json").is_file()
            assert not (bad_dir / "pets" / "cloudPet").exists()
            assert store.load().pack_storage_dir == str(custom_dir.resolve())
            assert app.wallpaper_catalog.storage_root == custom_dir.resolve()
            assert (custom_dir / wallpaper_rel_path).read_bytes() == image
            assert not (bad_dir / wallpaper_rel_path).exists()
        finally:
            app.storage_migration._commit_callback = orig_commit
    finally:
        app.shutdown()

    # 4) Startup fallback when configured custom drive is unplugged/missing:
    # must fall back to bundled shiyi WITHOUT erasing pack_storage_dir or pet_overrides!
    offline = r"Q:\MissingExternalDrive\Pets"
    raw_ini = store.path.read_text(encoding="utf-8").replace(
        f"pack_storage_dir = {custom_dir.resolve()}", f"pack_storage_dir = {offline}"
    )
    store.path.write_text(raw_ini, encoding="utf-8")

    app2 = DesktopPetApplication(
        qapp,
        settings_store=store,
        startup_manager=_make_fake_startup(),
        hook_factory=_make_fake_hook(),
        tray_factory=_make_fake_tray(),
        auto_check_updates=False,
    )
    try:
        assert app2.catalog.pet_id == "shiyi"
        assert app2.storage_fallback_reason != ""
        # Trigger a normal settings save (e.g. toggle sound) while offline:
        # must preserve pack_storage_dir, pet_id="cloudPet", and cloudPet's overrides!
        app2._save_settings(replace(app2._settings, sound_enabled=False))
        persisted = store.load(defer_pet_validation=True)
        assert persisted.pack_storage_dir == offline
        assert persisted.pet_id == "cloudPet"
        assert "cloudPet" in persisted.pet_overrides

        # Hub DisplayPage displays the offline fallback warning banner
        hub2 = app2.ui.open_hub("display")
        qapp.processEvents()
        warn = hub2.page.findChild(QLabel, "storageFallbackNotice")
        assert warn is not None and warn.text() == app2.storage_fallback_reason
    finally:
        app2.shutdown()
