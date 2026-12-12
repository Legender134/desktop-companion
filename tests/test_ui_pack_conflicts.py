from dataclasses import replace
from threading import Event

import pytest
from PySide6.QtWidgets import QAbstractButton, QLabel, QProgressBar

from shiyi_desktop_pet import pet_store_service
from shiyi_desktop_pet.hd_pack_service import DownloadCancelledError, HdPackEntry
from shiyi_desktop_pet.pet_store_service import CloudPackVariant, CloudPetEntry, PetStoreTaskState
from test_ui_surfaces import _local_pack_directory, button, library, make_app


def _test_pack_app(make_app, library, tmp_path, *, share_legacy_target=False):
    pets = tuple(replace(pet, is_bundled=False) if pet.pet_id == "ziling" else pet for pet in library.pets)
    app = make_app("ziling", snapshot=replace(library, pets=pets))
    store, legacy = app.pet_store, app.hd_packs
    store.hd_root = legacy.hd_root = tmp_path / "hd"
    store.user_pets_root = legacy.hd_root if share_legacy_target else tmp_path / "standard"
    store.uhd_root = tmp_path / "uhd"
    variants = {
        "standard": CloudPackVariant("standard", size_bytes=1024, sha256="a" * 64),
        "hd": CloudPackVariant("hd", size_bytes=3072, sha256="b" * 64),
        "uhd": CloudPackVariant("uhd", size_bytes=4096, sha256="c" * 64),
    }
    store.catalog = (
        CloudPetEntry("ziling", "紫灵", variants=variants),
        CloudPetEntry("songyu", "宋玉", variants={"uhd": variants["uhd"]}),
    )
    return app


@pytest.mark.parametrize("final_phase", ["complete", "error", "cancelled"])
def test_ui_r17_store_conflicts_preserve_other_actions_and_progress(
    make_app, library, tmp_path, monkeypatch, final_phase,
):
    app = _test_pack_app(make_app, library, tmp_path)
    store = app.pet_store
    _local_pack_directory(store.hd_root, "ziling")
    page = app.ui.open_hub("updates_feedback").page
    calls = []

    def begin(pet_id, tier):
        calls.append((pet_id, tier))
        store._cancels[pet_id] = Event()
        store.tasks[pet_id] = PetStoreTaskState(phase="downloading", tier=tier)
        store.stateChanged.emit()
        return True

    monkeypatch.setattr(store, "download_variant", begin)
    button(page, "standardPackDownload_ziling").click()
    assert calls == [("ziling", "standard")]

    for name in ("updatesHdUpdate_ziling", "uhdPackDownload_ziling"):
        blocked = button(page, name)
        assert not blocked.isEnabled()
        assert "其他档位正在下载或安装" in blocked.toolTip()
        assert "其他档位正在下载或安装" in blocked.accessibleDescription()
        blocked.click()
    assert calls == [("ziling", "standard")]
    assert button(page, "hdPackUseHd_ziling").isEnabled()
    assert button(page, "standardPackCancel_ziling").isEnabled()
    assert button(page, "uhdPackDownload_songyu").isEnabled()
    button(page, "uhdPackDownload_songyu").click()
    assert calls[-1] == ("songyu", "uhd")

    bar = page.findChild(QProgressBar, "standardPackProgress_ziling")
    remove = button(page, "hdPackRemove_ziling")
    assert remove.isEnabled()
    remove.click()
    assert remove.text() == "确认删除？"
    for done, percent in ((2**31, 50), (3 * 2**30, 75)):
        store._on_task_progress("ziling", done, 2**32)
        assert page.findChild(QProgressBar, "standardPackProgress_ziling") is bar
        assert bar.value() == percent
        assert button(page, "hdPackRemove_ziling") is remove
        assert remove.text() == "确认删除？"

    cancel = store._cancels["ziling"]
    if final_phase == "cancelled":
        button(page, "standardPackCancel_ziling").click()
        assert cancel.is_set()
    store._on_task_phase("ziling", "extracting")
    assert not button(page, "updatesHdUpdate_ziling").isEnabled()
    assert not button(page, "uhdPackDownload_ziling").isEnabled()
    assert page.findChild(QProgressBar, "standardPackProgress_ziling").maximum() == 0
    store._cancels.pop("ziling")
    if final_phase == "complete":
        _local_pack_directory(store.user_pets_root, "ziling")
    if final_phase == "error":
        store.tasks["ziling"] = PetStoreTaskState(phase="error", tier="standard", message="模拟下载失败")
    else:
        store.tasks.pop("ziling")
    store.stateChanged.emit()
    assert button(page, "updatesHdUpdate_ziling").isEnabled()
    assert button(page, "uhdPackDownload_ziling").isEnabled()
    assert page.findChild(QProgressBar, "uhdPackProgress_songyu") is not None


@pytest.mark.parametrize("shared_target", [False, True])
@pytest.mark.parametrize("first_owner", ["store", "legacy"])
def test_ui_r17_legacy_and_store_downloads_follow_install_target_lock(
    make_app, library, tmp_path, qtbot, monkeypatch, shared_target, first_owner,
):
    app = _test_pack_app(make_app, library, tmp_path, share_legacy_target=shared_target)
    store, legacy = app.pet_store, app.hd_packs
    legacy._on_catalog_finished(
        True, (HdPackEntry("ziling", "紫灵", size_bytes=1024, sha256="f" * 64),), "", True,
    )
    page = app.ui.open_hub("updates_feedback").page
    download_names = {"store": "standardPackDownload_ziling", "legacy": "hdPackDownload_ziling"}
    started = {"store": Event(), "legacy": Event()}

    def make_blocked_install(owner):
        def install(*args, cancel_event, **kwargs):
            started[owner].set()
            assert cancel_event.wait(5)
            raise DownloadCancelledError()
        return install

    monkeypatch.setattr(pet_store_service, "download_and_install_store_pack", make_blocked_install("store"))
    monkeypatch.setattr(legacy, "_install_pack", make_blocked_install("legacy"))
    try:
        button(page, download_names[first_owner]).click()
        qtbot.waitUntil(started[first_owner].is_set)
        other = "legacy" if first_owner == "store" else "store"
        next_button = button(page, download_names[other])
        assert next_button.isEnabled() == (not shared_target)
        if shared_target:
            assert "此安装目录已有下载或安装任务" in next_button.toolTip()
            accepted = legacy.download_pack("ziling") if other == "legacy" else store.download_variant("ziling", "standard")
            assert not accepted and not started[other].is_set()
        else:
            next_button.click()
            qtbot.waitUntil(started[other].is_set)
            assert page.findChild(QProgressBar, "standardPackProgress_ziling") is not None
            assert page.findChild(QProgressBar, "hdPackProgress_ziling") is not None
    finally:
        store.cancel_download("ziling")
        legacy.cancel_download("ziling")
        qtbot.waitUntil(lambda: not store.is_busy and not legacy.is_busy)
    for name in download_names.values():
        assert button(page, name).isEnabled()


@pytest.mark.parametrize("outcome", ["cancel", "complete"])
def test_ui_fix_delisted_store_download_keeps_progress_and_controls(
    make_app, library, tmp_path, qtbot, monkeypatch, outcome,
):
    app = _test_pack_app(make_app, library, tmp_path)
    app._auto_check_updates = False
    store = app.pet_store
    pet_id, other_id = "cloud-only", "another-cloud-pet"
    variant = CloudPackVariant("uhd", size_bytes=4000, sha256="a" * 64)
    standard = CloudPackVariant("standard", size_bytes=1000, sha256="b" * 64)
    original = CloudPetEntry(pet_id, "待下载角色", variants={"uhd": variant, "standard": standard})
    other = CloudPetEntry(other_id, "另一个角色", variants={"uhd": variant})
    store.catalog = (original,)
    refreshed = store.catalog
    monkeypatch.setattr(pet_store_service, "fetch_pet_store_catalog", lambda *_: refreshed)
    monkeypatch.setattr(app, "_reload_installed_pack", lambda *_args, **_kwargs: None)

    advance, extract, finish = Event(), Event(), Event()
    observed_cancel = {pet_id: Event(), other_id: Event()}
    installed = []
    store.packInstalled.connect(lambda installed_id, tier: installed.append((installed_id, tier)))

    def install(download_id, entry, root, *, progress_cb, phase_cb, cancel_event, **_kwargs):
        if download_id == pet_id:
            progress_cb(2000, 4000)
            assert advance.wait(10)
            progress_cb(3000, 4000)
            if outcome == "complete":
                assert extract.wait(10)
                phase_cb("extracting")
                assert finish.wait(10)
                if not cancel_event.is_set():
                    return _local_pack_directory(root, download_id)
        else:
            progress_cb(1000, 4000)
        assert cancel_event.wait(10)
        observed_cancel[download_id].set()
        raise DownloadCancelledError()

    monkeypatch.setattr(pet_store_service, "download_and_install_store_pack", install)
    page = app.ui.open_hub("updates_feedback").page
    progress_name = f"uhdPackProgress_{pet_id}"
    cancel_name = f"uhdPackCancel_{pet_id}"
    download_name = f"uhdPackDownload_{pet_id}"

    def refresh(entries):
        nonlocal refreshed
        refreshed = entries
        with qtbot.waitSignal(store.stateChanged, check_params_cb=lambda: not store.catalog_loading):
            assert store.refresh_catalog()
        assert store.catalog == entries and not store.catalog_error

    def assert_primary_progress(value):
        assert page.findChild(QProgressBar, progress_name) is progress
        assert progress.isVisible() and progress.value() == value
        assert page.findChild(QLabel, f"{progress_name}Percent") is percentage
        assert percentage.isVisible() and percentage.text() == f"{value}%"
        cancel = button(page, cancel_name)
        assert cancel.isVisible() and cancel.isEnabled()
        return cancel

    try:
        button(page, download_name).click()
        progress = page.findChild(QProgressBar, progress_name)
        assert progress is not None
        percentage = page.findChild(QLabel, f"{progress_name}Percent")
        assert percentage is not None
        qtbot.waitUntil(lambda: progress.value() == 50)
        assert_primary_progress(50)

        # A successful refresh changes the structure, even though the task's
        # originally selected variant is still present.
        refresh((original, other))
        assert_primary_progress(50)
        button(page, f"uhdPackDownload_{other_id}").click()
        qtbot.waitUntil(lambda: store.task_for(other_id).bytes_downloaded == 1000)
        assert_primary_progress(50)
        other_progress = page.findChild(QProgressBar, f"uhdPackProgress_{other_id}")
        assert other_progress is not None and other_progress.value() == 25

        # First delist the active tier, then the entire not-yet-installed pet.
        refresh((replace(original, variants={"standard": standard}), other))
        assert_primary_progress(50)
        refresh((other,))
        assert_primary_progress(50)
        assert store.entry_for(pet_id) is None
        assert page.findChild(QAbstractButton, download_name) is None
        assert page.findChild(QProgressBar, f"uhdPackProgress_{other_id}") is other_progress
        button(page, f"uhdPackCancel_{other_id}").click()
        qtbot.waitUntil(lambda: store.task_for(other_id).phase != "downloading")
        assert observed_cancel[other_id].is_set()
        assert_primary_progress(50)

        # Store progress coalesces signals within 100 ms.
        qtbot.wait(110)
        advance.set()
        qtbot.waitUntil(lambda: store.task_for(pet_id).bytes_downloaded == 3000)
        cancel = assert_primary_progress(75)
        if outcome == "cancel":
            cancel.click()
            qtbot.waitUntil(lambda: store.task_for(pet_id).phase != "downloading")
            assert observed_cancel[pet_id].is_set()
        else:
            extract.set()
            qtbot.waitUntil(lambda: store.task_for(pet_id).phase == "extracting")
            assert page.findChild(QProgressBar, progress_name) is progress
            assert progress.isVisible() and progress.minimum() == progress.maximum() == 0
            assert page.findChild(QLabel, f"{progress_name}Percent") is percentage
            assert percentage.isHidden() and not percentage.text()
            assert page.findChild(QAbstractButton, cancel_name) is None
            finish.set()
            qtbot.waitUntil(lambda: installed == [(pet_id, "uhd")])
        assert not store.is_busy and store.task_for(pet_id).phase == "idle"
        assert page.findChild(QProgressBar, progress_name) is None
        assert page.findChild(QAbstractButton, cancel_name) is None
        assert page.findChild(QAbstractButton, download_name) is None
    finally:
        store.cancel_download(pet_id)
        store.cancel_download(other_id)
        advance.set()
        extract.set()
        finish.set()
        qtbot.waitUntil(lambda: not store.is_busy)


def test_ui_fix_delisted_legacy_download_remains_cancellable(make_app, library, tmp_path, qtbot, monkeypatch):
    app = _test_pack_app(make_app, library, tmp_path)
    app._auto_check_updates = False
    app.pet_store.catalog = ()
    legacy = app.hd_packs
    pet_id = "legacy-only"
    original = HdPackEntry(pet_id, "独立原画资源", size_bytes=2000, sha256="e" * 64)
    entries = (original,)
    monkeypatch.setattr(legacy, "_fetch_catalog", lambda *_: entries)
    cancelled = Event()

    def install(entry, root, *, progress_cb, phase_cb, cancel_event):
        progress_cb(1000, 2000)
        assert cancel_event.wait(10)
        cancelled.set()
        raise DownloadCancelledError()

    monkeypatch.setattr(legacy, "_install_pack", install)

    def refresh():
        with qtbot.waitSignal(legacy.stateChanged, check_params_cb=lambda: not legacy.catalog_loading):
            assert legacy.refresh_catalog()
        assert legacy.catalog == entries and not legacy.catalog_error

    page = app.ui.open_hub("updates_feedback").page
    refresh()
    progress_name = f"hdPackProgress_{pet_id}"
    cancel_name = f"hdPackCancel_{pet_id}"
    try:
        button(page, f"hdPackDownload_{pet_id}").click()
        progress = page.findChild(QProgressBar, progress_name)
        assert progress is not None
        qtbot.waitUntil(lambda: progress.value() == 50)

        entries = ()
        refresh()
        assert legacy.entry_for(pet_id) is None
        assert page.findChild(QProgressBar, progress_name) is progress
        assert progress.isVisible() and progress.value() == 50
        cancel = button(page, cancel_name)
        assert cancel.isVisible() and cancel.isEnabled()
        cancel.click()
        qtbot.waitUntil(lambda: not legacy.is_busy)
        assert cancelled.is_set() and legacy.task_for(pet_id).phase == "idle"
        assert page.findChild(QProgressBar, progress_name) is None
        assert page.findChild(QAbstractButton, cancel_name) is None
    finally:
        legacy.cancel_download(pet_id)
        qtbot.waitUntil(lambda: not legacy.is_busy)
