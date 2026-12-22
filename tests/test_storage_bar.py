from hashlib import sha256
from pathlib import Path
from threading import Event, current_thread

from PySide6.QtWidgets import QAbstractButton, QFileDialog

from app_support import _controller
from shiyi_desktop_pet import storage_service
from shiyi_desktop_pet.storage_service import StorageUsage, StorageUsageCache, format_storage_size


def test_hub_storage_bars_share_background_usage_and_refresh_on_completion(qapp, qtbot, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    app, *_ = _controller(qapp)
    try:
        root = app.active_storage_root()
        index = root / "wallpapers" / "catalog.json"
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_bytes(b"{}")
        scans = []
        measure = storage_service.measure_storage_usage

        def observed_measure(path):
            scans.append((path, current_thread()))
            return measure(path)

        monkeypatch.setattr(storage_service, "measure_storage_usage", observed_measure)
        # Gallery and Updates link cleanly to Display's canonical storage card without duplicate bars.
        hub = app.ui.open_hub("gallery")
        assert getattr(hub.page, "storage_bar", None) is None
        gallery_link = hub.page.findChild(QAbstractButton, "galleryStorageLink")
        assert gallery_link is not None
        gallery_link.click()
        assert hub.page_key == "display"
        display_page = hub.page
        assert str(root) in display_page.storage_card.findChild(object, "storagePathLabel").text()
        qtbot.waitUntil(lambda: "2 B" in display_page.storage_usage_label.text())
        assert len(scans) == 1
        assert scans[0][1] is not current_thread()

        hub.show_page("updates_feedback")
        assert getattr(hub.page, "storage_bar", None) is None
        updates_link = hub.page.findChild(QAbstractButton, "updatesStorageLink")
        assert updates_link is not None
        updates_link.click()
        assert hub.page_key == "display"
        display_page = hub.page
        assert len(scans) == 1

        initial_measurement = app.storage_usage_cache.measurement
        app.pet_store.progress_pet_id = "shiyi"
        app.wallpapers.progress_asset_id = "wallpaper"
        try:
            for _ in range(3):
                app.pet_store.stateChanged.emit()
                app.wallpapers.stateChanged.emit()
                app.wallpapers.assetProgress.emit("wallpaper", "request", 1, 2)
        finally:
            app.pet_store.progress_pet_id = None
            app.wallpapers.progress_asset_id = None
        qapp.processEvents()
        assert app.storage_usage_cache.measurement is initial_measurement
        assert len(scans) == 1

        image = b"wallpaper"
        obj = index.parent / "objects" / f"{sha256(image).hexdigest()}.png"
        obj.parent.mkdir()
        obj.write_bytes(image)
        app.wallpapers.assetCompleted.emit("wallpaper", "request", str(obj))
        total = format_storage_size(len(image) + index.stat().st_size)
        qtbot.waitUntil(lambda: total in hub.page.storage_usage_label.text())
        assert len(scans) == 2

        pack = root / "pets" / "fixture" / "pet.json"
        pack.parent.mkdir(parents=True)
        pack.write_bytes(b"test pack bytes")
        app.pet_store.packInstalled.emit("fixture", "standard")
        installed_total = format_storage_size(len(image) + index.stat().st_size + pack.stat().st_size)
        qtbot.waitUntil(lambda: installed_total in hub.page.storage_usage_label.text())
        assert len(scans) == 3
        pack.unlink()
        app.pet_store.record_variant_removed("fixture", "standard")
        qtbot.waitUntil(lambda: total in hub.page.storage_usage_label.text())
        assert len(scans) == 4

        destination = tmp_path / "custom"
        destination.mkdir()
        assert app.switch_pack_storage(destination, migrate_existing=False)
        qtbot.waitUntil(lambda: "0 B" in hub.page.storage_usage_label.text())
        assert str(destination) in hub.page.storage_card.findChild(object, "storagePathLabel").text()
        assert [path for path, _ in scans] == [root] * 4 + [destination]

        picker_calls = []

        def choose_directory(parent, title, default):
            picker_calls.append((parent, default))
            return ""

        monkeypatch.setattr(QFileDialog, "getExistingDirectory", choose_directory)
        hub.page.storage_change_btn.click()
        assert picker_calls == [(hub, str(destination))]

        # Storage settings remain reachable with no pet window.
        assert app.close_instance(app.primary_instance.instance_id)
        empty_hub = app.ui.open_hub("gallery")
        empty_hub.page.findChild(QAbstractButton, "galleryStorageLink").click()
        assert empty_hub.page_key == "display"
        empty_hub.page.storage_change_btn.click()
        assert picker_calls[-1] == (empty_hub, str(destination))
        assert len(picker_calls) == 2
        assert len(scans) == 5
    finally:
        app.shutdown()


def test_storage_cache_discards_measurement_from_previous_root(qtbot, tmp_path, monkeypatch):
    old, new = tmp_path / "old", tmp_path / "new"
    started = Event()
    finish_old = Event()
    scanned = []

    def measure(root: Path) -> StorageUsage:
        scanned.append(root)
        if root == old:
            started.set()
            finish_old.wait(5)
            return StorageUsage(total_bytes=700)
        return StorageUsage(total_bytes=900)

    monkeypatch.setattr(storage_service, "measure_storage_usage", measure)
    cache = StorageUsageCache(old)
    shown_results = []
    cache.changed.connect(lambda: shown_results.append(cache.measurement))
    try:
        cache.request()
        qtbot.waitUntil(started.is_set)
        cache.invalidate(new)
        cache.request()
        finish_old.set()
        qtbot.waitUntil(lambda: cache.measurement is not None)
        assert scanned == [old, new]
        assert cache.root == new
        assert cache.measurement.usage.total_bytes == 900
        assert cache.measurement.free_bytes is not None
        assert shown_results == [None, cache.measurement]
    finally:
        finish_old.set()
        cache.stop()
