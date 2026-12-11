from dataclasses import replace
import os
from pathlib import Path, PureWindowsPath
import threading

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QFileDialog, QMessageBox

from shiyi_desktop_pet import app as app_module, hd_pack_service
from shiyi_desktop_pet.addon_pack import ADDON_MANIFEST_NAME
from shiyi_desktop_pet.hd_pack_service import HdPackEntry
from shiyi_desktop_pet.large_install_gate import (
    DEFAULT_LARGE_INSTALL_BYTES, InstallRequest, confirm_install_request, is_c_drive,
)
from shiyi_desktop_pet.modular_pack_service import AddonPackEntry, MusicPackEntry
from shiyi_desktop_pet.pet_store_service import CloudPackVariant, CloudPetEntry
from shiyi_desktop_pet.settings import SettingsStore
from shiyi_desktop_pet.storage_service import format_storage_size

from test_storage_service import _copy_bundled_shiyi, _make_fake_hook, _make_fake_startup, _make_fake_tray


@pytest.fixture
def application(qapp, tmp_path, monkeypatch):
    roaming = tmp_path / "Roaming"
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setattr(app_module, "is_c_drive", lambda path: True)
    store = SettingsStore(roaming / "DesktopCompanion" / "settings.ini")
    host = app_module.DesktopPetApplication(
        qapp, settings_store=store, startup_manager=_make_fake_startup(), hook_factory=_make_fake_hook(),
        tray_factory=_make_fake_tray(), auto_check_updates=False,
    )
    try:
        yield host
    finally:
        host.shutdown()


def _choose_button(qapp, label, prompts):
    def click():
        dialog = qapp.activeModalWidget()
        if isinstance(dialog, QMessageBox):
            buttons = {button.text(): button for button in dialog.buttons()}
            prompts.append((dialog.text(), dialog.informativeText(), set(buttons)))
            if label in buttons:
                buttons[label].click()
            else:
                dialog.reject()

    QTimer.singleShot(0, click)


def _catalog(application, size=DEFAULT_LARGE_INSTALL_BYTES):
    url = "https://example.test/pack.zip"
    app = application
    app.hd_packs._catalog = (HdPackEntry("shiyi", "Test Pet", download_url=url, size_bytes=size),)
    app.pet_store.catalog = (CloudPetEntry("shiyi", "Test Pet", variants={
        tier: CloudPackVariant(tier=tier, download_url=url, size_bytes=size)
        for tier in ("standard", "hd", "uhd")
    }),)
    app.addon_packs._catalog = (AddonPackEntry("shiyi", "wide", "Test Addon", "", "", "", "", url, "", size),)
    app.music_packs._catalog = (MusicPackEntry("songs", "Test Music", "", "", 1, "", url, "", size),)


@pytest.mark.parametrize("source,subdir", [
    ("store_standard", "pets"), ("store_hd", "hd-packs"), ("store_uhd", "uhd-packs"),
    ("legacy_hd", "hd-packs"), ("addon", "addon-packs"), ("music", "music-packs"),
])
def test_gate_precedes_claim_and_task_state(application, source, subdir):
    app = application
    _catalog(app)
    tier = source.removeprefix("store_")
    if source.startswith("store_"):
        controller, start, task = app.pet_store, lambda: app.pet_store.download_variant("shiyi", tier), ("shiyi",)
    elif source == "legacy_hd":
        controller, start, task = app.hd_packs, lambda: app.hd_packs.download_pack("shiyi"), ("shiyi",)
    elif source == "addon":
        controller, start, task = app.addon_packs, lambda: app.addon_packs.start_download("shiyi", "wide"), ("shiyi", "wide")
    else:
        controller, start, task = app.music_packs, lambda: app.music_packs.start_download("songs"), ("songs",)
    real_gate = controller.confirm_large_install
    requests = []
    prompts = []

    def gate(root, size, is_update):
        assert not controller.is_busy
        assert controller.task_for(*task).phase == "idle"
        assert not hd_pack_service._ACTIVE_PACK_DOWNLOADS
        requests.append((root, size))
        return real_gate(root, size, is_update)

    controller.confirm_large_install = gate
    for _ in range(2):
        _choose_button(app.qapp, "取消", prompts)
        start()
        assert not controller.is_busy
        assert controller.task_for(*task).phase == "idle"
    assert requests == [(app.active_storage_root() / subdir, DEFAULT_LARGE_INSTALL_BYTES)] * 2
    assert len(prompts) == 2
    assert app.settings_store.load().confirmed_large_install_roots == frozenset()
    controller.confirm_large_install = lambda root, download_bytes, is_update: False
    start()
    assert not controller.is_busy
    assert controller.task_for(*task).phase == "idle"


def test_threshold_drive_and_custom_root(application, tmp_path, monkeypatch):
    app = application
    root = app.active_storage_root()
    size = DEFAULT_LARGE_INSTALL_BYTES
    assert is_c_drive(PureWindowsPath(r"c:\pets"))
    assert not is_c_drive(PureWindowsPath(r"D:\pets"))
    assert app._confirm_large_install(root / "pets", size - 1, False)
    with monkeypatch.context() as drive:
        drive.setattr(app_module, "is_c_drive", lambda path: False)
        assert app._confirm_large_install(root / "pets", size, False)
    assert app._confirm_large_install(tmp_path / "other-pets", size, False)
    assert app.switch_pack_storage(tmp_path / "custom", migrate_existing=False)
    assert app._confirm_large_install(app.active_storage_root() / "pets", size, False)


def test_request_is_revalidated_after_the_confirmation(tmp_path):
    initial = InstallRequest(tmp_path / "before", "old catalog entry", 250, False)
    changed = InstallRequest(tmp_path / "after", "new catalog entry", 350, True)
    responses = iter((initial, changed, None))
    confirmations = []

    def confirm(root, size, is_update):
        confirmations.append((root, size, is_update))
        return True

    # A nested Qt event can change the request or make the task unavailable.
    assert confirm_install_request(lambda: next(responses), confirm, lambda: None) is None
    assert confirmations == [(initial.root, 250, False), (changed.root, 350, True)]


def test_continue_persists_per_default_root_and_dialog_reports_estimate(application, tmp_path, monkeypatch):
    app = application
    root = app.active_storage_root().resolve()
    size = 12 * 1024**2
    app._large_install_threshold_bytes = size
    prompts = []
    _choose_button(app.qapp, "继续下载", prompts)
    assert app._confirm_large_install(root / "pets", size, True)
    text, details, buttons = prompts[0]
    assert "更新" in text
    assert str(root) in details
    assert format_storage_size(size) in details and "可用空间" in details and "解压空间" in details
    assert buttons == {"继续下载", "先改到其他盘", "取消"}
    saved = app.settings_store.load()
    assert saved.confirmed_large_install_roots == {os.path.normcase(str(root))}
    app._settings = saved
    assert app._confirm_large_install(root / "music-packs", size, False)

    new_default = tmp_path / "new-default"
    monkeypatch.setattr(app, "active_storage_root", lambda: new_default)
    monkeypatch.setattr(app, "_default_storage_root", new_default)
    _choose_button(app.qapp, "取消", prompts)
    assert not app._confirm_large_install(new_default / "pets", size, False)
    assert len(prompts) == 2


@pytest.mark.parametrize("outcome", ["sync", "async", "failed", "cancelled"])
def test_change_root_retries_only_after_success(application, tmp_path, monkeypatch, qtbot, outcome):
    app = application
    old_root = app.active_storage_root()
    target = tmp_path / "new"
    _catalog(app)
    if outcome in {"async", "failed"}:
        _copy_bundled_shiyi(old_root / "pets" / "visitor", pet_id="visitor")
    addon = target / "addon-packs" / "shiyi" / "wide"
    addon.mkdir(parents=True)
    (addon / ADDON_MANIFEST_NAME).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a: "" if outcome == "cancelled" else str(target))
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    if outcome == "failed":
        def fail_commit(*args):
            raise OSError("simulated storage commit failure")
        monkeypatch.setattr(app.storage_migration, "_commit_callback", fail_commit)

    started = threading.Event()
    destinations = []
    update_states = []

    def install(entry, root, **_):
        destinations.append((root, entry.version, app.storage_migration.state.phase))
        started.set()
        return addon

    def refresh_catalog_on_switch(ok, _):
        if ok:
            app.addon_packs._catalog = (replace(app.addon_packs.catalog[0], version="changed"),)

    def record_download_state():
        task = app.addon_packs.task_for("shiyi", "wide")
        if task.phase == "downloading":
            update_states.append(task.is_update)

    monkeypatch.setattr(app.addon_packs, "_install_pack", install)
    app.storage_migration.migrationCompleted.connect(refresh_catalog_on_switch)
    app.addon_packs.stateChanged.connect(record_download_state)
    prompts = []
    _choose_button(app.qapp, "先改到其他盘", prompts)
    app.addon_packs.start_download("shiyi", "wide")
    assert len(prompts) == 1
    assert not app.addon_packs.is_busy
    if outcome in {"async", "failed"}:
        assert app.storage_migration.is_busy
    if outcome in {"sync", "async"}:
        qtbot.waitUntil(started.is_set, timeout=5000)
        assert destinations == [(target / "addon-packs", "changed", "done")]
        assert update_states == [True]
    else:
        qtbot.waitUntil(lambda: not app.storage_migration.is_busy, timeout=5000)
        assert not started.is_set()
        assert app.active_storage_root() == old_root
        _choose_button(app.qapp, "取消", prompts)
        app.addon_packs.start_download("shiyi", "wide")
        assert len(prompts) == 2
    assert app.settings_store.load().confirmed_large_install_roots == frozenset()
