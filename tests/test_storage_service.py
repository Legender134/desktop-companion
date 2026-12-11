"""Tests for custom install path and custom pet pack storage (settings, migration, rollback, fallback, Hub UI)."""

from __future__ import annotations

from dataclasses import replace
import hashlib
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


def test_wallpaper_cache_migration_rolls_back_index_and_objects(qapp, tmp_path: Path):
    source, target = tmp_path / "source", tmp_path / "target"
    source_index, source_object = _make_wallpaper_cache(source, b"new catalog", b"new bytes")
    target_index, old_object = _make_wallpaper_cache(target, b"old catalog", b"previous bytes")
    installed_object = old_object.parent / source_object.name
    installed_object.write_bytes(b"old unusable copy under the new object name")

    def commit(*args):
        assert target_index.read_bytes() == b"new catalog"
        assert installed_object.read_bytes() == b"new bytes"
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
