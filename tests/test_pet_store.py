"""Exercise pet-store publishing, installation, and the Gallery workflow."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import http.cookiejar
import io
import json
from pathlib import Path
import sys
import threading
import urllib.error
import urllib.request
import zipfile

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QAbstractButton

from app_support import FakeHook, FakeStartup, FakeTray
from pack_support import dynamic_manifest, write_fixture_atlases, write_manifest
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.hd_pack_service import HdPackController
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet import pet_store_service
from shiyi_desktop_pet.pet_store_service import (
    PetStoreController,
    download_and_install_store_pack,
    fetch_pet_store_catalog,
)
from shiyi_desktop_pet.settings import AppSettings, SettingsStore
from shiyi_desktop_pet.update_service import DownloadCancelledError, cleanup_update_artifacts

_SERVER_PARENT = Path(__file__).resolve().parents[1] / "server"
if str(_SERVER_PARENT) not in sys.path:
    sys.path.insert(0, str(_SERVER_PARENT))

from desktop_companion_server.app import ServerConfig, create_server


@pytest.fixture
def backend(tmp_path):
    server = create_server(ServerConfig(
        host="127.0.0.1", port=0, data_dir=tmp_path / "server",
        admin_password="store-fixture-password", session_secret="c" * 64,
    ))
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", server.app
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def _http(base_url, path, *, body=None, method=None, opener=None, headers=None):
    headers = dict(headers or {})
    if isinstance(body, dict):
        body = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base_url + path, data=body, headers=headers, method=method)
    return (opener.open if opener else urllib.request.urlopen)(request, timeout=5)


def _json(base_url, path, **kwargs):
    with _http(base_url, path, **kwargs) as response:
        return json.load(response)


def _admin(base_url):
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    assert _json(base_url, "/admin/login", body={"password": "store-fixture-password"}, opener=opener)["ok"]
    return opener


def _write_pack(root, pet_id, *, hd=False):
    manifest = dynamic_manifest(pet_id)
    if hd:
        manifest["pixelRatio"] = 2.0
    directory = write_manifest(root, manifest)
    write_fixture_atlases(directory, manifest)
    return directory


def _archive(directory, *, extra=None):
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        for path in sorted(directory.iterdir()):
            archive.write(path, f"{directory.name}/{path.name}")
        if extra:
            archive.writestr(extra, "invalid test entry")
    return payload.getvalue()


def _sha(payload):
    return hashlib.sha256(payload).hexdigest()


@pytest.fixture
def published_pet(backend, tmp_path, qapp):
    base_url, app = backend
    opener = _admin(base_url)
    pet_id = "nangongwan"
    standard = _archive(_write_pack(tmp_path / "standard-source", pet_id))
    hd = _archive(_write_pack(tmp_path / "hd-source", pet_id, hd=True))
    preview_path = tmp_path / "preview.webp"
    preview = QImage(24, 40, QImage.Format.Format_RGBA8888)
    preview.fill(Qt.GlobalColor.transparent)
    for y in range(6, 34):
        for x in range(4, 20):
            preview.setPixelColor(x, y, QColor("#9d5ccd"))
    assert preview.save(str(preview_path), "WEBP", 100)
    preview_bytes = preview_path.read_bytes()
    uploaded = _json(base_url, "/admin/api/pet-store/upload/nangongwan.zip",
                     body=standard, method="PUT", opener=opener)
    uploaded_preview = _json(base_url, "/admin/api/pet-store/preview/nangongwan.webp",
                             body=preview_bytes, method="PUT", opener=opener)
    assert uploaded["sha256"] == _sha(standard)
    assert uploaded["size_bytes"] == len(standard)
    assert uploaded_preview["sha256"] == _sha(preview_bytes)
    assert uploaded_preview["size_bytes"] == len(preview_bytes)
    hd_filename = "nangongwan-hd.zip"
    (app.hd_packs.hd_dir / hd_filename).write_bytes(hd)
    app.hd_packs.upsert_pack({
        "pet_id": pet_id, "display_name": "南宫婉", "filename": hd_filename, "sha256": _sha(hd),
        "version": "2.1.0", "fps": 24, "resolution": "384×416", "pixel_ratio": 2.0,
        "description": "高清资源包说明",
    }, base_url)
    metadata = {
        "pet_id": pet_id, "display_name": "南宫婉", "description": "来自云端的灵伴",
        "tags": ["变身", "陪伴"], "accent_color": "#9D5CCD", "sort_order": 10,
        "preview_filename": "nangongwan.webp", "variants": {
            "standard": {"filename": "nangongwan.zip", "version": "1.0.0", "fps": 12,
                         "resolution": "192×208", "pixel_ratio": 1.0},
        },
    }
    assert _json(base_url, "/admin/api/pet-store/upsert", body=metadata, opener=opener)["ok"]
    return pet_id, opener, standard, preview_bytes, metadata


def test_store_endpoints_publish_merge_range_and_prune(backend, published_pet):
    base_url, app = backend
    pet_id, admin, standard, preview_bytes, metadata = published_pet
    with _http(base_url, "/api/v1/pet-store") as response:
        assert response.headers["Cache-Control"] == "no-cache"
        [pet] = json.load(response)["pets"]
    assert pet["pet_id"] == pet_id
    assert pet["tags"] == metadata["tags"]
    assert pet["accent_color"] == "#9D5CCD"
    assert pet["preview_sha256"] == _sha(preview_bytes)
    assert pet["preview_url"].startswith(f"{base_url}/downloads/pet-store/previews/nangongwan.webp")
    [legacy] = _json(base_url, "/api/v1/hd-packs")["packs"]
    hd = pet["variants"]["hd"]
    assert hd["tier"] == "hd"
    for key in ("sha256", "size_bytes", "fps", "resolution", "pixel_ratio", "version",
                "description", "download_url", "filename", "updated_at"):
        assert hd[key] == legacy[key]
    std = pet["variants"]["standard"]
    assert std["tier"] == "standard"
    assert std["sha256"] == _sha(standard)
    assert std["size_bytes"] == len(standard)
    with urllib.request.urlopen(pet["preview_url"], timeout=5) as response:
        assert response.headers.get_content_type() == "image/webp"
        assert response.headers["Cache-Control"] == "public, max-age=86400"
        assert response.read() == preview_bytes
    with _http(base_url, "/downloads/pet-store/nangongwan.zip", headers={"Range": "bytes=1-5"}) as response:
        assert response.status == 206
        assert response.headers["Content-Range"] == f"bytes 1-5/{len(standard)}"
        assert response.read() == standard[1:6]
    with pytest.raises(urllib.error.HTTPError) as unauthorized:
        _json(base_url, "/admin/api/pet-store")
    assert unauthorized.value.code == 401
    listing = _json(base_url, "/admin/api/pet-store", opener=admin)
    assert listing["ok"] and len(listing["pets"]) == len(listing["files"]) == len(listing["previews"]) == 1
    for path in ("/downloads/pet-store/previews/folder%2Fnangongwan.webp",
                 "/downloads/pet-store/folder%2Fnangongwan.zip"):
        with pytest.raises(urllib.error.HTTPError) as invalid:
            _http(base_url, path)
        assert invalid.value.code in {400, 404}

    explicit = {**metadata, "variants": {"hd": {"filename": "store-hd.zip", "version": "3.0.0"}}}
    _json(base_url, "/admin/api/pet-store/upload/store-hd.zip",
          body=standard, method="PUT", opener=admin)
    assert _json(base_url, "/admin/api/pet-store/upsert", body=explicit, opener=admin)["ok"]
    variant = _json(base_url, "/api/v1/pet-store")["pets"][0]["variants"]["hd"]
    assert variant["download_url"] == f"{base_url}/downloads/pet-store/store-hd.zip"
    assert variant["version"] == "3.0.0"
    assert _json(base_url, f"/admin/api/pet-store/{pet_id}", method="DELETE", opener=admin)["ok"]
    assert _json(base_url, "/api/v1/pet-store") == {"pets": []}
    listing = _json(base_url, "/admin/api/pet-store", opener=admin)
    assert listing["files"] == listing["previews"] == []
    assert (app.hd_packs.hd_dir / legacy["filename"]).is_file()
    assert _json(base_url, "/admin/api/pet-store/upsert",
                 body={"pet_id": pet_id, "display_name": "南宫婉", "variants": {}}, opener=admin)["ok"]
    [hd_only] = _json(base_url, "/api/v1/pet-store")["pets"]
    assert hd_only["variants"] == {"hd": hd}


def test_registry_loads_standalone_hd_and_overlays_user_packs(tmp_path):
    bundled, user, hd = (tmp_path / name for name in ("bundled", "user", "hd"))
    _write_pack(bundled, "shiyi")
    _write_pack(user, "nangongwan")
    standalone = _write_pack(hd, "songyu", hd=True)
    overlay = _write_pack(hd, "nangongwan", hd=True)
    for root in (bundled, user, hd):
        (root / ".tmp").mkdir()
        (root / ".staging-incomplete").mkdir()
    enabled = set()
    registry = PetRegistry(bundled, user, hd_root=hd, hd_enabled_supplier=lambda: frozenset(enabled))
    snapshot = registry.refresh()
    assert snapshot.issues == ()
    assert not snapshot.by_id("nangongwan").is_hd_pack
    songyu = snapshot.by_id("songyu")
    assert songyu.is_hd_pack and not songyu.is_bundled and songyu.manifest_path.parent == standalone
    enabled.add("nangongwan")
    overlays = registry.refresh().by_id("nangongwan")
    assert overlays.is_hd_pack and not overlays.is_bundled and overlays.manifest_path.parent == overlay
    (overlay / "pet.json").write_text("{}", encoding="utf-8")
    snapshot = registry.refresh()
    assert snapshot.issues == ()
    assert snapshot.by_id("nangongwan").manifest_path.parent == user / "nangongwan"


@pytest.fixture
def controller(backend, tmp_path):
    base_url, _ = backend
    store = PetStoreController(
        server_url=base_url, user_pets_root=tmp_path / "pets", hd_root=tmp_path / "hd-packs",
        preview_cache_dir=tmp_path / "previews",
    )
    try:
        yield store
    finally:
        store.shutdown()


def test_store_controller_catalog_previews_install_remove(qapp, qtbot, controller, published_pet, backend):
    pet_id, *_ = published_pet
    base_url, app = backend
    [entry] = fetch_pet_store_catalog(base_url)
    assert entry.display_name == "南宫婉"
    assert entry.variants.keys() == {"standard", "hd"}
    controller.refresh_catalog()
    qtbot.waitUntil(lambda: any(controller.preview_cache_dir.glob("*")), timeout=6000)
    qtbot.waitUntil(lambda: controller.preview_for(pet_id) is not None, timeout=6000)
    assert controller.catalog_loaded and controller.entry_for(pet_id) == entry
    assert any(controller.preview_cache_dir.iterdir())
    (app.pet_store.previews_dir / "nangongwan.webp").unlink()
    cached = PetStoreController(
        server_url=base_url, user_pets_root=controller.user_pets_root,
        hd_root=controller.hd_root, preview_cache_dir=controller.preview_cache_dir,
    )
    try:
        cached.refresh_catalog()
        qtbot.waitUntil(lambda: cached.preview_for(pet_id) is not None, timeout=6000)
    finally:
        cached.shutdown()
    for tier, root in (("standard", controller.user_pets_root), ("hd", controller.hd_root)):
        with qtbot.waitSignal(controller.packInstalled, timeout=6000) as installed:
            assert controller.download_variant(pet_id, tier)
        assert installed.args == [pet_id, tier]
        assert (root / pet_id / "pet.json").is_file()
        assert controller.installed_size_bytes(pet_id, tier) > 0
    assert controller.is_standard_installed(pet_id) and controller.is_hd_installed(pet_id)
    with qtbot.waitSignal(controller.packRemoved, timeout=1000) as removed:
        assert controller.remove_variant(pet_id, "standard")
    assert removed.args == [pet_id, "standard"]
    assert not controller.is_standard_installed(pet_id) and controller.is_hd_installed(pet_id)
    with qtbot.waitSignal(controller.packInstalled, timeout=6000):
        assert controller.download_variant(pet_id, "standard")
    with qtbot.waitSignal(controller.packRemoved, timeout=1000) as removed:
        assert controller.remove_variant(pet_id, "hd")
    assert removed.args == [pet_id, "hd"]
    assert controller.is_standard_installed(pet_id) and not controller.is_hd_installed(pet_id)
    assert controller.remove_pet(pet_id)
    assert not controller.is_standard_installed(pet_id)


def test_store_install_rejects_invalid_archive_hash_and_cancellation(backend, published_pet, tmp_path):
    base_url, _ = backend
    pet_id, admin, _, _, metadata = published_pet
    [entry] = fetch_pet_store_catalog(base_url)
    variant = entry.variants["standard"]
    target = tmp_path / "install"
    with pytest.raises(ValueError, match="SHA-256"):
        download_and_install_store_pack(pet_id, replace(variant, sha256="0" * 64), target)
    cancelled = threading.Event()
    with pytest.raises(DownloadCancelledError):
        download_and_install_store_pack(
            pet_id, variant, target, progress_cb=lambda *_: cancelled.set(), cancel_event=cancelled,
        )
    pack = tmp_path / "standard-source" / pet_id
    unsafe = _archive(pack, extra=f"{pet_id}/../out-of-pack.txt")
    _json(base_url, "/admin/api/pet-store/upload/invalid.zip", body=unsafe, method="PUT", opener=admin)
    _json(base_url, "/admin/api/pet-store/upsert",
          body={**metadata, "variants": {"standard": {"filename": "invalid.zip"}}}, opener=admin)
    [entry] = fetch_pet_store_catalog(base_url)
    with pytest.raises(ValueError, match="非法路径"):
        download_and_install_store_pack(pet_id, entry.variants["standard"], target)
    assert not list(target.iterdir())


def test_controller_cancels_active_download(qapp, qtbot, controller, published_pet, monkeypatch):
    pet_id, *_ = published_pet
    began, ended = threading.Event(), threading.Event()

    def block_install(*args, cancel_event, **kwargs):
        began.set()
        assert cancel_event.wait(5)
        ended.set()
        raise DownloadCancelledError()

    monkeypatch.setattr(pet_store_service, "download_and_install_store_pack", block_install)
    controller.refresh_catalog()
    qtbot.waitUntil(lambda: controller.entry_for(pet_id) is not None, timeout=6000)
    assert controller.download_variant(pet_id, "standard")
    qtbot.waitUntil(began.is_set)
    controller.cancel_download(pet_id)
    qtbot.waitUntil(ended.is_set)
    qtbot.waitUntil(lambda: controller.task_for(pet_id).phase not in {"downloading", "extracting"})
    assert not controller.is_standard_installed(pet_id)


def test_store_and_legacy_controller_coordinate_same_hd_destination(
    qapp, qtbot, controller, published_pet, monkeypatch,
):
    pet_id, *_ = published_pet
    legacy = HdPackController(server_url=controller.server_url, hd_root=controller.hd_root)
    began = threading.Event()

    def block_install(*args, cancel_event, **kwargs):
        began.set()
        assert cancel_event.wait(5)
        raise DownloadCancelledError()

    monkeypatch.setattr(pet_store_service, "download_and_install_store_pack", block_install)
    try:
        controller.refresh_catalog()
        legacy.refresh_catalog()
        qtbot.waitUntil(lambda: controller.catalog_loaded and legacy.catalog_loaded, timeout=6000)
        assert controller.download_variant(pet_id, "hd")
        qtbot.waitUntil(began.is_set)
        assert not legacy.download_pack(pet_id)
        assert legacy.remove_pack(pet_id)
        qtbot.waitUntil(lambda: controller.task_for(pet_id).phase == "idle")
        with qtbot.waitSignal(legacy.packInstalled, timeout=6000):
            assert legacy.download_pack(pet_id)
        assert controller.is_hd_installed(pet_id)
    finally:
        legacy.shutdown()


@pytest.fixture
def gallery_app(qapp, tmp_path, controller, backend):
    _write_pack(tmp_path / "bundled", "shiyi")
    store = SettingsStore(tmp_path / "settings.ini")
    store.save(AppSettings(pet_id="nangongwan"))
    app = DesktopPetApplication(
        qapp, settings_store=store, startup_manager=FakeStartup(),
        hook_factory=FakeHook, tray_factory=FakeTray, server_url=backend[0],
        pet_store_controller=controller, auto_check_updates=False,
        pet_registry=PetRegistry(
            tmp_path / "bundled", controller.user_pets_root, hd_root=controller.hd_root,
            hd_enabled_supplier=lambda: store.load().hd_pack_pets,
        ),
    )
    try:
        yield app
    finally:
        app.shutdown()
        app.window.close()


def _click(qtbot, hub, name):
    button = hub.page.findChild(QAbstractButton, name)
    assert button is not None, name
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)


def test_gallery_cloud_standard_hd_toggle_and_uninstall(qtbot, gallery_app, published_pet):
    app = gallery_app
    pet_id, *_ = published_pet
    hub = app.ui.open_hub("gallery")
    _click(qtbot, hub, "rescan")
    qtbot.waitUntil(lambda: hub.page.findChild(QAbstractButton, f"cloudPet_{pet_id}") is not None, timeout=6000)
    _click(qtbot, hub, f"cloudPet_{pet_id}")
    _click(qtbot, hub, f"galleryStoreDownloadStd_{pet_id}")
    qtbot.waitUntil(lambda: app.pet_registry.snapshot.by_id(pet_id) is not None, timeout=6000)
    assert app.pet_store.is_standard_installed(pet_id)
    _click(qtbot, hub, f"pet_{pet_id}")
    _click(qtbot, hub, "usePet")
    assert app.catalog.pet_id == pet_id and not app.catalog.is_hd_pack
    _click(qtbot, hub, f"galleryHdDownload_{pet_id}")
    qtbot.waitUntil(lambda: app.catalog.is_hd_pack, timeout=6000)
    assert app.pet_store.is_hd_installed(pet_id)
    _click(qtbot, hub, f"gallery_hd_mode_{pet_id}_default")
    assert not app.catalog.is_hd_pack
    _click(qtbot, hub, f"gallery_hd_mode_{pet_id}_hd")
    assert app.catalog.is_hd_pack
    _click(qtbot, hub, f"galleryUninstallPet_{pet_id}")
    assert app.catalog.pet_id == "shiyi"
    assert app.pet_registry.snapshot.by_id(pet_id) is None
    assert not (app.pet_store.user_pets_root / pet_id).exists()
    assert not (app.pet_store.hd_root / pet_id).exists()
    assert pet_id not in app.settings.hd_pack_pets


def test_gallery_shows_startup_migration_notice(qtbot, gallery_app, published_pet):
    app = gallery_app
    pet_id, *_ = published_pet
    assert app.catalog.pet_id == "shiyi"
    assert app._migrated_missing_pet_id == pet_id
    hub = app.ui.open_hub("gallery")
    assert hub.page.findChild(QAbstractButton, "galleryBrowseMigration") is not None
    app.pet_store.refresh_catalog()
    qtbot.waitUntil(lambda: app.pet_store.entry_for(pet_id) is not None, timeout=6000)
    _click(qtbot, hub, "galleryBrowseMigration")
    assert hub.browsing == pet_id
    _click(qtbot, hub, "galleryDismissMigration")
    assert app._migrated_missing_pet_id is None
    assert hub.page.findChild(QAbstractButton, "galleryBrowseMigration") is None


def test_gallery_hd_only_removals_release_active_pack(qtbot, gallery_app, published_pet):
    app = gallery_app
    pet_id, *_ = published_pet
    hub = app.ui.open_hub("gallery")
    app.pet_store.refresh_catalog()
    qtbot.waitUntil(lambda: app.pet_store.entry_for(pet_id) is not None, timeout=6000)
    _click(qtbot, hub, f"cloudPet_{pet_id}")
    _click(qtbot, hub, f"galleryStoreDownloadHd_{pet_id}")
    qtbot.waitUntil(lambda: app.pet_registry.snapshot.by_id(pet_id) is not None, timeout=6000)
    _click(qtbot, hub, "usePet")
    assert app.catalog.is_hd_pack and not app.pet_store.is_standard_installed(pet_id)
    assert hub.page.findChild(QAbstractButton, f"gallery_hd_mode_{pet_id}_default") is None
    app.dispatch_menu(MenuCommand("hd_pack_mode", False, pet_id))
    assert app.catalog.pet_id == pet_id and app.catalog.is_hd_pack

    _click(qtbot, hub, f"galleryStoreDownloadStd_{pet_id}")
    qtbot.waitUntil(
        lambda: hub.page.findChild(QAbstractButton, f"gallery_hd_mode_{pet_id}_default") is not None,
        timeout=6000,
    )
    _click(qtbot, hub, f"gallery_hd_mode_{pet_id}_default")
    app.dispatch_menu(MenuCommand("store_remove_variant", "standard", pet_id))
    assert app.catalog.pet_id == pet_id and app.catalog.is_hd_pack
    assert not app.pet_store.is_standard_installed(pet_id)
    app.dispatch_menu(MenuCommand("hd_pack_remove", target=pet_id))
    assert app.catalog.pet_id == "shiyi"
    assert not app.pet_store.is_hd_installed(pet_id)


def test_cleanup_user_pack_staging_preserves_installed_pets(tmp_path):
    user_pets = tmp_path / "pets"
    installed = _write_pack(user_pets, "nangongwan")
    for name in (".tmp", "nangongwan.staging-abandoned", ".staging-abandoned"):
        directory = user_pets / name
        directory.mkdir()
        (directory / "partial").write_bytes(b"partial")
    (user_pets / "nangongwan.staging-abandoned" / "pet.json").write_bytes((installed / "pet.json").read_bytes())
    cleanup_update_artifacts(tmp_path / "updates", user_pets_dir=user_pets)
    assert list(user_pets.iterdir()) == [installed]
    assert (installed / "pet.json").is_file()
