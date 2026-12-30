"""Tests for lossless 4K character wallpaper server route, client download, and Songyu Hub buttons."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import http.cookiejar
import io
import json
from pathlib import Path
import threading
import urllib.error
import urllib.request

import pytest
from PySide6.QtCore import QByteArray, QBuffer, QIODevice
from PySide6.QtGui import QImage, QImageReader
from PySide6.QtWidgets import QAbstractButton

from app_support import FakeHook, FakeStartup, FakeTray, MemorySettingsStore, _StaticPetRegistry
from server.desktop_companion_server.app import ServerConfig, create_server
from shiyi_desktop_pet import wallpaper_service, wallpaper_sync
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.windows_wallpaper import WallpaperSnapshot
from shiyi_desktop_pet.wallpaper_service import (
    VerifiedWallpaper,
    WallpaperAsset,
    WallpaperCatalog,
    WallpaperDownloadController,
    download_wallpaper,
    wallpaper_for_pet,
)


def _start_test_server(tmp_path: Path):
    config = ServerConfig(
        host="127.0.0.1",
        port=0,
        data_dir=tmp_path / "server_data",
        admin_password="test-password-123",
    )
    server = create_server(config)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    return server, base_url


def test_server_wallpaper_upload_and_lossless_download(tmp_path: Path):
    server, base_url = _start_test_server(tmp_path)
    try:
        payload = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 512
        expected_sha = hashlib.sha256(payload).hexdigest()

        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        login_req = urllib.request.Request(
            f"{base_url}/admin/login",
            data=json.dumps({"password": "test-password-123"}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with opener.open(login_req, timeout=10) as resp:
            assert resp.status == 200

        upload_req = urllib.request.Request(
            f"{base_url}/admin/api/wallpapers/upload/songyu_wallpaper_4k.png",
            data=payload,
            method="PUT",
            headers={
                "Content-Length": str(len(payload)),
                "Content-Type": "application/octet-stream",
            },
        )
        with opener.open(upload_req, timeout=10) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        assert info["ok"] is True
        assert info["sha256"] == expected_sha
        assert info["size_bytes"] == len(payload)
        assert info["download_url"].endswith("/downloads/wallpapers/songyu_wallpaper_4k.png")

        # Client lossless download verifies exact SHA-256 and writes identical bytes
        asset = WallpaperAsset(
            pet_id="songyu",
            filename="songyu_wallpaper_4k.png",
            default_save_name="宋玉_4K原画壁纸.png",
            title="宋玉 4K 原画壁纸",
            resolution="3840×2160",
            size_bytes=len(payload),
            sha256=expected_sha,
        )
        progress_seen: list[tuple[int, int]] = []
        dest = tmp_path / "out" / "宋玉_4K原画壁纸.png"
        saved = download_wallpaper(
            asset,
            dest,
            server_url=base_url,
            on_progress=lambda d, t: progress_seen.append((d, t)),
        )
        assert saved == dest
        assert dest.read_bytes() == payload
        assert progress_seen and progress_seen[-1][0] == len(payload)

        # Corrupted/mismatched SHA-256 is rejected without leaving partial files behind
        bad_asset = replace(asset, sha256="0" * 64)
        bad_dest = tmp_path / "out" / "bad.png"
        with pytest.raises(RuntimeError, match="SHA-256"):
            download_wallpaper(bad_asset, bad_dest, server_url=base_url)
        assert not bad_dest.exists()
    finally:
        server.shutdown()
        server.server_close()


def test_songyu_hub_displays_4k_wallpaper_button_and_downloads(tmp_path: Path, qapp, qtbot, monkeypatch):
    server, base_url = _start_test_server(tmp_path)
    try:
        payload = b"\x89PNG\r\n\x1a\n" + b"LOSSLESS-4K-SONGYU" * 1024
        sha = hashlib.sha256(payload).hexdigest()
        (tmp_path / "server_data" / "wallpapers" / "songyu_wallpaper_4k.png").write_bytes(payload)

        fake_asset = replace(wallpaper_for_pet("songyu"), size_bytes=len(payload), sha256=sha)
        monkeypatch.setattr(
            "shiyi_desktop_pet.wallpaper_service.PET_WALLPAPERS",
            {"songyu": fake_asset},
        )

        # Build registry with shiyi + songyu
        bundled_dir = Path(__file__).resolve().parents[1] / "src/shiyi_desktop_pet/resources/pets"
        reg_snap = PetRegistry(bundled_root=bundled_dir, user_root=tmp_path / "empty_user").refresh()
        shiyi_def = reg_snap.by_id("shiyi")
        songyu_def = reg_snap.by_id("songyu")
        assert shiyi_def is not None and songyu_def is not None

        store = MemorySettingsStore(replace(AppSettings(), pet_id="songyu", gaze_enabled=False))
        app = DesktopPetApplication(
            qapp,
            settings_store=store,
            startup_manager=FakeStartup(),
            pet_registry=_StaticPetRegistry(shiyi_def, songyu_def),
            hook_factory=FakeHook,
            tray_factory=FakeTray,
            server_url=base_url,
            auto_check_updates=False,
        )
        try:
            app.start(startup=True)
            app.animation_timer.stop()

            hub = app.ui.open_hub("gallery")
            qapp.processEvents()
            assert hub.page.findChild(QAbstractButton, "galleryWallpaper_songyu") is not None

            # Browsing shiyi does NOT display Songyu's wallpaper button
            hub.browse("shiyi")
            qapp.processEvents()
            assert hub.page.findChild(QAbstractButton, "galleryWallpaper_songyu") is None
            assert hub.page.findChild(QAbstractButton, "galleryWallpaper_shiyi") is None

            # Actions page for active Songyu also displays the 4K wallpaper button
            hub.show_page("actions")
            qapp.processEvents()
            assert hub.page.findChild(QAbstractButton, "actionsWallpaper_songyu") is not None

            # Trigger async download and verify lossless bytes arrive cleanly
            dest = tmp_path / "downloaded_songyu.png"
            done_paths: list[str] = []
            app.wallpapers.completed.connect(lambda _pid, p: done_paths.append(p))
            app.dispatch_menu(MenuCommand("download_wallpaper", "songyu", str(dest)))
            qtbot.waitUntil(lambda: len(done_paths) == 1, timeout=5000)
            assert Path(done_paths[0]).read_bytes() == payload
            hub.close()
        finally:
            app.shutdown()
    finally:
        server.shutdown()
        server.server_close()


class _Response(io.BytesIO):
    status = 200

    def __init__(self, url, payload, content_type=None, *, headers=None):
        super().__init__(payload)
        self.url = url
        self.headers = {"Content-Length": str(len(payload))} if headers is None else headers
        if content_type is not None:
            self.headers["Content-Type"] = content_type

    def geturl(self):
        return self.url


def _image_bytes(fmt="PNG"):
    image = QImage(12, 8, QImage.Format.Format_RGB32)
    image.fill(0xFFC67355)
    data = QByteArray()
    buffer = QBuffer(data)
    assert buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer, fmt)
    buffer.close()
    return bytes(data)


def _entry(payload, *, asset_id="spring", pet_id="shiyi", form_id=None, filename="spring.png", mime="image/png"):
    return {
        "id": asset_id, "pet_id": pet_id, "form_id": form_id, "title": "春日壁纸", "filename": filename,
        "mime_type": mime, "width": 12, "height": 8, "size_bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(), "is_default": True,
    }


@pytest.mark.parametrize(("kind", "extension"), [("png", "png"), ("jpeg", "jpg"), ("webp", "webp"), ("bmp", "bmp")])
def test_wallpaper_decoders_use_the_header_without_probing_other_plugins(tmp_path, monkeypatch, kind, extension):
    opened = []

    class Reader(QImageReader):
        def size(self):
            assert not self.autoDetectImageFormat() and not self.decideFormatFromContent()
            opened.append(bytes(self.format()))
            return super().size()

    monkeypatch.setattr(wallpaper_sync, "QImageReader", Reader)
    monkeypatch.setattr(wallpaper_service, "QImageReader", Reader)
    path = tmp_path / "TranscodedWallpaper"
    data = _image_bytes(kind.upper())
    path.write_bytes(data)
    assert wallpaper_sync._read_picture(path).extension == extension
    if kind != "bmp":
        asset = wallpaper_service._catalog_asset(_entry(data, filename=f"wall.{extension}", mime=f"image/{kind}"))
        wallpaper_service._verify_image(path, asset)
    assert opened == [kind.encode()] * (1 if kind == "bmp" else 2)


@pytest.mark.parametrize("data", [b"<svg/>", b"RIFF1234WAVE", b"\x89PNG\r\n\x1a\nbroken", b"\xff\xd8broken"])
def test_invalid_wallpaper_bytes_cannot_use_a_misleading_extension(tmp_path, data):
    path = tmp_path / "wall.png"
    path.write_bytes(data)
    with pytest.raises(ValueError):
        wallpaper_sync._read_picture(path)
    with pytest.raises(RuntimeError):
        wallpaper_service._verify_image(path, wallpaper_service._catalog_asset(_entry(data)))


def test_explicit_catalog_selection_applies_stable_copy_with_follow_off(tmp_path, qapp, qtbot, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    original = tmp_path / "original.jpg"
    original.write_bytes(_image_bytes("JPEG"))
    class Desktop:
        current = WallpaperSnapshot(original, "10", "0")

        def snapshot(self):
            return self.current

        def apply(self, snapshot, *, expected):
            assert expected == self.current
            self.current = snapshot

    desktop = Desktop()
    stable = tmp_path / "stable"
    server, url = _start_test_server(tmp_path)
    try:
        payload = _image_bytes()
        store = server.app.wallpapers
        store.save_upload_stream("spring.png", io.BytesIO(payload), len(payload), len(payload))
        store.publish_catalog({"wallpapers": [_entry(payload)]})
        app = DesktopPetApplication(
            qapp, settings_store=MemorySettingsStore(AppSettings(active_instances=())),
            startup_manager=FakeStartup(), hook_factory=FakeHook, tray_factory=FakeTray,
            server_url=url, auto_check_updates=False, wallpaper_backend=desktop, wallpaper_sync_root=stable,
        )
        try:
            with qtbot.waitSignal(app.wallpapers.catalogChanged):
                assert app.wallpapers.refresh_catalog()
            assert desktop.current.path == original
            with qtbot.waitSignal(app.wallpapers.assetCompleted):
                app.dispatch_menu(MenuCommand("set_wallpaper_asset", "spring"))
            assert not app.settings.wallpaper_sync_enabled
            qtbot.waitUntil(lambda: desktop.current.path.parent == stable / "applied")
            assert desktop.current.path.read_bytes() == payload
        finally:
            app.shutdown()
        assert desktop.current.path.read_bytes() == payload
    finally:
        server.shutdown()
        server.server_close()


def _catalog_bytes(*entries, revision="test-revision"):
    return json.dumps({"schema_version": 1, "revision": revision, "wallpapers": entries}).encode()


def _http_error(url, code):
    return urllib.error.HTTPError(url, code, "offline", {}, None)


def test_catalog_retains_valid_metadata_offline_and_accepts_authoritative_empty(tmp_path):
    data = _image_bytes()
    pet_default = _entry(data)
    form_default = _entry(data, asset_id="rain", form_id="rain")
    body = _catalog_bytes(pet_default, form_default)
    status = 200

    def open_catalog(request, *, timeout):
        assert request.full_url == "https://wallpapers.example/api/v1/wallpapers"
        if status != 200:
            raise _http_error(request.full_url, status)
        return _Response(request.full_url, body)

    catalog = WallpaperCatalog(tmp_path, server_url="https://wallpapers.example", opener=open_catalog)
    builtin = replace(wallpaper_for_pet("songyu"), id="songyu_wallpaper_4k")
    assert catalog.default_for("songyu") == builtin
    assert catalog.default_for("songyu", trusted_only=True) is None
    body = b"{}"
    assert not catalog.refresh()
    assert catalog.default_for("songyu", trusted_only=True) is None
    body = _catalog_bytes(pet_default, form_default)
    status = 404
    assert catalog.refresh()
    assert catalog.default_for("songyu", trusted_only=True) == builtin
    status = 200
    assert catalog.refresh()
    assert catalog.default_for("shiyi", "rain", trusted_only=True).id == "rain"
    assert catalog.default_for("shiyi", "snow", trusted_only=True).id == "spring"
    assert [asset.id for asset in catalog.for_pet("shiyi")] == ["spring", "rain"]
    assert [asset.id for asset in catalog.for_pet("shiyi", "snow")] == ["spring"]
    assert (tmp_path / "wallpapers" / "catalog.json").is_file()

    status = 404
    offline = WallpaperCatalog(tmp_path, server_url=catalog.server_url, opener=open_catalog)
    assert not offline.refresh()
    assert offline.assets == catalog.assets
    assert offline.default_for("shiyi", "rain", trusted_only=True).id == "rain"
    assert WallpaperCatalog(tmp_path, server_url="https://other.example").by_id("rain") is None

    status, body = 200, _catalog_bytes(revision="empty")
    assert offline.refresh()
    assert offline.revision == "empty"
    assert offline.assets == ()
    assert offline.default_for("songyu") is None
    status = 404
    restarted = WallpaperCatalog(tmp_path, server_url=catalog.server_url, opener=open_catalog)
    assert not restarted.refresh()
    assert restarted.assets == ()


def test_invalid_server_configuration_preserves_legacy_availability(tmp_path):
    def opener(*args, **kwargs):
        pytest.fail("An invalid server address must not make network requests")

    catalog = WallpaperCatalog(tmp_path, server_url="https://", opener=opener)
    assert not catalog.refresh()
    assert catalog.default_for("songyu").id == "songyu_wallpaper_4k"
    assert catalog.default_for("songyu", trusted_only=True) is None


@pytest.mark.parametrize("invalid_fields", [
    {"filename": "../spring.png"}, {"filename": "NUL.png"}, {"filename": "spring.jpg"},
    {"id": "bad/id"}, {"form_id": "bad/form"}, {"sha256": "g" * 64},
    {"size_bytes": 0}, {"size_bytes": 64 * 1024 * 1024 + 1}, {"width": True},
    {"height": 16_385}, {"width": 16_000, "height": 16_000}, {"mime_type": "image/gif"},
])
def test_invalid_catalog_leaves_previous_snapshot_and_disk_bytes_intact(tmp_path, invalid_fields):
    entry = _entry(b"metadata only")
    body = _catalog_bytes(entry)

    def opener(request, *, timeout):
        return _Response(request.full_url, body)

    catalog = WallpaperCatalog(tmp_path, server_url="https://wallpapers.example", opener=opener)
    assert catalog.refresh()
    cache_file = tmp_path / "wallpapers" / "catalog.json"
    saved = cache_file.read_bytes()
    body = _catalog_bytes(entry | invalid_fields, revision="rejected")
    assert not catalog.refresh()
    assert catalog.revision == "test-revision"
    assert cache_file.read_bytes() == saved


def test_catalog_rejects_duplicates_oversize_body_and_https_downgrade(tmp_path):
    entry = _entry(b"metadata only")
    body, final_url = _catalog_bytes(entry), "https://wallpapers.example/api/v1/wallpapers"

    def opener(request, *, timeout):
        return _Response(final_url, body, headers={})

    catalog = WallpaperCatalog(tmp_path, server_url="https://wallpapers.example", opener=opener)
    assert catalog.refresh()
    for invalid in (_catalog_bytes(entry, entry), _catalog_bytes(entry, entry | {"id": "other"}), b" " * (256 * 1024 + 1)):
        body = invalid
        assert not catalog.refresh()
    body = _catalog_bytes(revision="downgrade")
    final_url = "http://wallpapers.example/api/v1/wallpapers"
    assert not catalog.refresh()
    assert catalog.default_for("shiyi", trusted_only=True).id == "spring"


def test_http_response_does_not_enable_automatic_download(tmp_path, qtbot):
    pinned = replace(wallpaper_for_pet("songyu"), id="songyu_wallpaper_4k")
    pinned_entry = _entry(b"metadata only", asset_id=pinned.id, pet_id=pinned.pet_id, filename=pinned.filename)
    pinned_entry.update(width=pinned.width, height=pinned.height, size_bytes=pinned.size_bytes, sha256=pinned.sha256)
    body = _catalog_bytes(_entry(b"other"), pinned_entry)

    def opener(request, *, timeout):
        # Even an HTTPS redirect cannot authenticate metadata from an HTTP request.
        return _Response(request.full_url.replace("http:", "https:", 1), body)

    catalog = WallpaperCatalog(tmp_path, server_url="http://wallpapers.example", opener=opener)
    assert catalog.refresh()
    assert catalog.default_for("shiyi").id == "spring"
    assert catalog.default_for("shiyi", trusted_only=True) is None
    assert catalog.default_for("songyu", trusted_only=True).sha256 == pinned.sha256
    assert not catalog.is_trusted(replace(pinned, sha256="a" * 64))
    controller = WallpaperDownloadController(catalog=catalog)
    try:
        assert controller.start_asset_download(catalog.by_id("spring"), automatic=True) is None
        results = []
        controller.request_official("shiyi", None, results.append)
        assert results == [None]
    finally:
        controller.shutdown()


@pytest.mark.parametrize(("change", "error"), [
    ({"sha256": "0" * 64}, "SHA-256"),
    ({"width": 13}, "尺寸"),
    ({"filename": "spring.webp", "mime_type": "image/webp"}, "格式"),
])
def test_dynamic_download_rejects_invalid_image_without_replacing_export(tmp_path, change, error):
    payload = _image_bytes()
    body = _catalog_bytes(_entry(payload) | change)

    def opener(request, *, timeout):
        return _Response(request.full_url, body if "/api/" in request.full_url else payload)

    catalog = WallpaperCatalog(tmp_path, server_url="https://wallpapers.example", opener=opener)
    assert catalog.refresh()
    asset = catalog.by_id("spring")
    destination = tmp_path / "wallpaper.png"
    destination.write_bytes(b"existing export")
    with pytest.raises(RuntimeError, match=error):
        download_wallpaper(asset, destination, server_url=catalog.server_url, opener=opener)
    assert destination.read_bytes() == b"existing export"
    assert not list(tmp_path.glob(".wallpaper-*.tmp"))


def test_managed_download_reuses_verified_object_and_exports_with_actual_extension(tmp_path, qtbot):
    payload = _image_bytes("JPEG")
    body = _catalog_bytes(_entry(payload, filename="spring.jpeg", mime="image/jpeg"))
    downloads = []

    def opener(request, *, timeout):
        if "/api/" in request.full_url:
            return _Response(request.full_url, body)
        downloads.append(request.full_url)
        return _Response(request.full_url, payload, "image/jpeg")

    catalog = WallpaperCatalog(tmp_path / "storage", server_url="https://wallpapers.example", opener=opener)
    assert catalog.refresh()
    asset = catalog.by_id("spring")
    controller = WallpaperDownloadController(catalog=catalog)
    exports, legacy, progress = [], [], []
    controller.exportCompleted.connect(lambda *args: exports.append(args))
    controller.completed.connect(lambda *args: legacy.append(args))
    controller.assetProgress.connect(lambda *args: progress.append(args))
    try:
        with qtbot.waitSignal(controller.assetCompleted) as completed:
            request_id = controller.start_asset_download(asset, automatic=True)
        object_path = catalog.object_path(asset)
        assert completed.args == [asset.id, request_id, str(object_path)]
        assert progress[-1] == (asset.id, request_id, len(payload), len(payload))
        assert object_path == catalog.storage_root / "wallpapers" / "objects" / f"{asset.sha256}.jpg"
        assert object_path.read_bytes() == payload
        assert exports == legacy == []

        with qtbot.waitSignal(controller.assetCompleted) as completed:
            export_id = controller.start_asset_download(asset, tmp_path / "my-wallpaper.png")
            assert export_id != request_id
            assert exports == []
        exported = tmp_path / "my-wallpaper.jpg"
        assert completed.args == [asset.id, export_id, str(exported)]
        assert exports == [(asset.id, export_id, str(exported))]
        assert legacy == []
        assert exported.read_bytes() == payload
        assert downloads == ["https://wallpapers.example/downloads/wallpapers/spring.jpeg"]

        with qtbot.waitSignal(controller.completed):
            assert controller.start_download("shiyi", tmp_path / "legacy-pet-export.jpg")
        assert legacy == [("shiyi", str(tmp_path / "legacy-pet-export.jpg"))]
        assert not controller.start_download("songyu", tmp_path / "not-in-catalog.png")

        object_path.write_bytes(b"corrupt cache")
        with qtbot.waitSignal(controller.assetCompleted):
            assert controller.start_asset_download(asset, automatic=True) is not None
        assert object_path.read_bytes() == payload
        assert len(downloads) == 2
    finally:
        controller.shutdown()


def test_async_refresh_blocks_storage_rebind_and_runs_only_latest_official_request(tmp_path, qtbot):
    payload = _image_bytes()
    body = _catalog_bytes(_entry(payload, pet_id="shiyi"), _entry(payload, asset_id="rain", pet_id="other"))
    release = threading.Event()
    requests = []

    def opener(request, *, timeout):
        requests.append(request.full_url)
        if "/api/" in request.full_url:
            assert release.wait(timeout=5)
            return _Response(request.full_url, body)
        return _Response(request.full_url, payload)

    catalog = WallpaperCatalog(tmp_path / "first", server_url="https://wallpapers.example", opener=opener)
    controller = WallpaperDownloadController(catalog=catalog)
    context = []
    refreshed_on = []
    controller.catalogChanged.connect(lambda: refreshed_on.append(threading.current_thread()))
    try:
        assert not controller.busy
        assert controller.refresh_catalog()
        assert controller.catalog_busy and controller.busy
        with pytest.raises(RuntimeError, match="资源目录"):
            controller.set_storage_root(tmp_path / "second")
        controller.request_official("shiyi", None, lambda path: context.append(("old", path)))
        controller.request_official("other", None, lambda path: context.append(("new", path)))
        assert context == [("old", None)]
        release.set()
        qtbot.waitUntil(lambda: len(context) == 2)
        assert refreshed_on == [threading.current_thread()]
        assert not controller.busy
        asset = catalog.by_id("rain")
        assert context[1] == ("new", VerifiedWallpaper(catalog.object_path(asset), asset.sha256))
        assert len(requests) == 2

        controller.set_storage_root(tmp_path / "second")
        assert catalog.by_id("rain") is None
        assert catalog.storage_root == tmp_path / "second"
        controller.storage_switch_in_progress = lambda: True
        assert not controller.refresh_catalog()
        controller.request_official("other", None, lambda path: context.append(("migrating", path)))
        assert context[-1] == ("migrating", None)
    finally:
        release.set()
        controller.shutdown()


def test_official_requests_supersede_waiting_requests_during_export(tmp_path, qtbot):
    images = {name: _image_bytes() for name in ("manual.png", "current.png", "stale.png")}
    entries = [_entry(payload, asset_id=name.removesuffix(".png"), pet_id=name.removesuffix(".png"), filename=name)
               for name, payload in images.items()]
    body = _catalog_bytes(*entries)
    release = threading.Event()
    downloads = []

    def opener(request, *, timeout):
        if "/api/" in request.full_url:
            return _Response(request.full_url, body)
        filename = request.full_url.rsplit("/", 1)[-1]
        downloads.append(filename)
        if filename == "manual.png":
            assert release.wait(timeout=5)
        return _Response(request.full_url, images[filename])

    catalog = WallpaperCatalog(tmp_path / "storage", server_url="https://wallpapers.example", opener=opener)
    assert catalog.refresh()
    controller = WallpaperDownloadController(catalog=catalog)
    context = []
    try:
        manual = catalog.by_id("manual")
        assert controller.start_asset_download(manual, tmp_path / "manual.png") is not None
        assert controller.download_busy
        controller.request_official("stale", None, lambda path: context.append(("stale", path)))
        controller.request_official("current", None, lambda path: context.append(("current", path)))
        controller.cancel_download()
        release.set()
        qtbot.waitUntil(lambda: len(context) == 2)
        assert context[0] == ("stale", None)
        asset = catalog.by_id("current")
        assert context[1] == ("current", VerifiedWallpaper(catalog.object_path(asset), asset.sha256))
        assert not (tmp_path / "manual.png").exists()
        assert downloads[-1] == "current.png"
        assert "stale.png" not in downloads
    finally:
        release.set()
        controller.shutdown()


@pytest.mark.parametrize("phase", ["writing", "verified", "committed", "queued", "managed"])
def test_v27_wallpaper_commit_wins_late_cancel_without_authorizing_apply(tmp_path, qtbot, monkeypatch, phase):
    from shiyi_desktop_pet import wallpaper_service as service

    payload = _image_bytes()
    body = _catalog_bytes(_entry(payload))
    destination = tmp_path / "export.png"
    destination.write_bytes(b"original")

    def opener(request, *, timeout):
        if "/api/" in request.full_url:
            return _Response(request.full_url, body)
        return _Response(request.full_url, payload, "image/png")

    catalog = WallpaperCatalog(tmp_path / "storage", server_url="https://wallpapers.example", opener=opener)
    assert catalog.refresh()
    asset = catalog.by_id("spring")
    controller = WallpaperDownloadController(catalog=catalog)
    exports, cancels, results = [], [], []
    controller.exportCompleted.connect(lambda *args: exports.append(args))
    controller.assetCancelled.connect(lambda *args: cancels.append(args))
    original_verify, original_replace = service._verify_image, service.os.replace

    def verify(*args):
        original_verify(*args)
        if phase == "verified":
            controller.cancel_download()

    def commit(source, path):
        original_replace(source, path)
        if phase == "committed" and Path(path) == destination:
            controller.cancel_download()

    def read(*args, **kwargs):
        controller.cancel_download()
        return real_stream(*args, **kwargs)

    real_stream = service.stream_download
    if phase == "writing":
        monkeypatch.setattr(service, "stream_download", read)
    monkeypatch.setattr(service, "_verify_image", verify)
    monkeypatch.setattr(service.os, "replace", commit)
    try:
        request_id = controller.start_asset_download(
            asset, None if phase == "managed" else destination, done=results.append,
        )
        assert request_id
        # Keep the GUI event loop parked until the real queued completion is pending.
        worker = controller._worker
        worker.join(5)
        assert not worker.is_alive()
        controller._on_done("stale", str(destination), "", False)
        assert controller.download_busy and not results
        if phase in ("queued", "managed"):
            controller.cancel_download()
        qtbot.waitUntil(lambda: bool(results))
        assert results == [None]  # No further desktop changes after cancellation.
        assert not list(tmp_path.glob(".wallpaper-*.tmp"))
        if phase in ("queued", "committed"):
            assert destination.read_bytes() == payload
            assert exports == [(asset.id, request_id, str(destination))]
            assert not cancels
        else:
            assert destination.read_bytes() == b"original"
            assert not exports
            assert cancels == [(asset.id, request_id)]
    finally:
        controller.shutdown()



@pytest.mark.parametrize("late_cancel", [False, True])
def test_wallpaper_export_survives_response_close_failure_after_replace(tmp_path, qtbot, late_cancel):
    payload = _image_bytes()
    body = _catalog_bytes(_entry(payload))
    destination = tmp_path / "export.png"
    destination.write_bytes(b"original")
    closed = []

    class BrokenCloseResponse(_Response):
        def close(self):
            if self.closed:
                return
            closed.append(destination.read_bytes())
            super().close()
            if late_cancel:
                controller.cancel_download()
            raise OSError("injected HTTP response close failure")

    def opener(request, *, timeout):
        if "/api/" in request.full_url:
            return _Response(request.full_url, body)
        return BrokenCloseResponse(request.full_url, payload, "image/png")

    catalog = WallpaperCatalog(tmp_path / "storage", server_url="https://wallpapers.example", opener=opener)
    assert catalog.refresh()
    controller = WallpaperDownloadController(catalog=catalog)
    asset = catalog.by_id("spring")
    exports, cancels, failures, results = [], [], [], []
    controller.exportCompleted.connect(lambda *args: exports.append(args))
    controller.assetCancelled.connect(lambda *args: cancels.append(args))
    controller.assetFailed.connect(lambda *args: failures.append(args))

    try:
        request_id = controller.start_asset_download(asset, destination, done=results.append)
        assert request_id
        qtbot.waitUntil(lambda: bool(results))
        assert closed == [payload]  # The actual replacement preceded the failing response close.
        assert destination.read_bytes() == payload
        assert exports == [(asset.id, request_id, str(destination))]
        assert not cancels and not failures
        assert results == [None if late_cancel else VerifiedWallpaper(destination, asset.sha256)]
        assert not list(tmp_path.glob(".wallpaper-*.tmp"))
    finally:
        controller.shutdown()
