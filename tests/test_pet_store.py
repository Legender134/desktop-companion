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
import wave
import zipfile

import pytest
from PySide6.QtCore import QObject, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QAbstractButton

from app_support import FakeHook, FakeStartup, FakeTray
from pack_support import dynamic_manifest, write_fixture_atlases, write_manifest
from shiyi_desktop_pet import _animation_atlas, _pack_archive_io, audio_player, hd_pack_service, pet_store_service
from shiyi_desktop_pet._pack_archive_io import valid_install_transaction_id
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.hd_pack_service import HdPackController, PackFileAccess
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.pet_store_service import (
    CloudPackVariant,
    CloudPetEntry,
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


@pytest.mark.parametrize("source_kind", ("index", "sidecar", "standalone", "directory"))
def test_build_store_ingests_prebuilt_standard_packs(qapp, tmp_path, monkeypatch, source_kind):
    from tools import build_pet_store_packs as builder

    pet_id = "nangongwan3d"
    source_dir = tmp_path / "standard"
    source_dir.mkdir()
    pack = _write_pack(source_dir if source_kind == "directory" else tmp_path / "pack", pet_id)
    atlas_path = pack / "spritesheet.webp"
    atlas = QImage(str(atlas_path))
    atlas.setPixelColor(4, 4, QColor("red"))
    assert atlas.save(str(atlas_path), "WEBP")

    filename = f"{pet_id}-standard-v2.3.0.zip"
    supplied_bytes = _archive(pack)
    if source_kind != "directory":
        (source_dir / filename).write_bytes(supplied_bytes)
    meta = {
        "pet_id": pet_id, "tier": "standard", "filename": filename, "version": "2.3.0",
        "fps": 24, "pixel_ratio": 1.5,  # Packaging derives these two fields from the actual pack.
        "sha256": _sha(supplied_bytes), "size_bytes": len(supplied_bytes),
    }
    if source_kind in ("index", "sidecar"):
        (source_dir / f"{pet_id}-standard-v1.0.0.zip").write_bytes(b"unselected older archive")
    if source_kind == "index":
        (source_dir / "standard_tiers.meta.json").write_text(json.dumps({"packs": [meta]}), encoding="utf-8")
    if source_kind == "sidecar":
        (source_dir / f"{pet_id}-standard.meta.json").write_text(json.dumps(meta), encoding="utf-8")

    bundled_root = tmp_path / "bundled"
    _write_pack(bundled_root, "nangongwan")
    monkeypatch.setattr(builder, "PACKAGE", bundled_root)
    monkeypatch.setattr(builder, "SOURCE_PETS", bundled_root)
    monkeypatch.setattr(builder, "DEFAULT_PETS", ("nangongwan",))

    uploads = {}
    upserts = {}

    class RecordingPublisher:
        def __init__(self, server):
            assert server == "https://example.test"

        def post(self, route, payload):
            if route == "/admin/api/pet-store/upsert":
                upserts[payload["pet_id"]] = payload

        def upload(self, route, path, sha256, size_bytes):
            payload = path.read_bytes()
            assert sha256 == _sha(payload)
            assert size_bytes == len(payload)
            uploads[route] = payload

    monkeypatch.setattr(builder, "ReleasePublisher", RecordingPublisher)
    output = source_dir if source_kind == "index" else tmp_path / "output"
    assert builder.main([
        "--standard-dir", str(source_dir), "--output", str(output),
        "--upload", "--server", "https://example.test", "--password", "fixture",
    ]) == 0
    built_in, imported = json.loads((output / "catalog.json").read_text(encoding="utf-8"))["pets"]
    assert built_in["pet_id"] == "nangongwan"
    assert imported["pet_id"] == pet_id
    standard = imported["variants"]["standard"]
    assert standard["fps"] == 6
    assert standard["pixel_ratio"] == 1.0
    assert standard["resolution"] == "192×208"
    if source_kind == "directory":
        assert standard["version"] == builder.VERSION
        with zipfile.ZipFile(output / standard["filename"]) as archive:
            assert archive.read(f"{pet_id}/pet.json") == (pack / "pet.json").read_bytes()
    else:
        assert standard["filename"] == filename
        assert standard["version"] == "2.3.0"
        assert (output / filename).read_bytes() == supplied_bytes
        assert standard["sha256"] == _sha(supplied_bytes)
        assert standard["size_bytes"] == len(supplied_bytes)
        assert uploads[f"/admin/api/pet-store/upload/{filename}"] == supplied_bytes

    preview = output / "previews" / imported["preview_filename"]
    preview_bytes = preview.read_bytes()
    preview_image = QImage.fromData(preview_bytes)
    assert preview_image.hasAlphaChannel()
    assert preview_image.pixelColor(1, 0).alpha() == 0
    assert imported["preview_sha256"] == _sha(preview_bytes)
    assert imported["preview_size_bytes"] == len(preview_bytes)
    assert uploads[f"/admin/api/pet-store/preview/{preview.name}"] == preview_bytes
    published = upserts[pet_id]["variants"]["standard"]
    assert published["filename"] == standard["filename"]
    assert published["fps"] == standard["fps"]
    assert published["pixel_ratio"] == standard["pixel_ratio"]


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
    with unauthorized.value as response:
        assert response.code == 401
    listing = _json(base_url, "/admin/api/pet-store", opener=admin)
    assert listing["ok"] and len(listing["pets"]) == len(listing["files"]) == len(listing["previews"]) == 1
    for path in ("/downloads/pet-store/previews/folder%2Fnangongwan.webp",
                 "/downloads/pet-store/folder%2Fnangongwan.zip"):
        with pytest.raises(urllib.error.HTTPError) as invalid:
            _http(base_url, path)
        with invalid.value as response:
            assert response.code in {400, 404}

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
        variant = entry.variants[tier]
        with qtbot.waitSignal(controller.packInstalled, timeout=6000) as installed:
            assert controller.download_variant(pet_id, tier)
            assert controller.task_for(pet_id).message == f"正在下载 {entry.display_name} {variant.label}…"
        assert installed.args == [pet_id, tier]
        assert (root / pet_id / "pet.json").is_file()
        receipt = json.loads((root / pet_id / ".pack-receipt.json").read_text(encoding="utf-8"))
        assert valid_install_transaction_id(receipt.pop("transaction_id"))
        assert receipt == {
            "sha256": variant.sha256, "size_bytes": variant.size_bytes,
            "installed_size_bytes": sum(f.stat().st_size for f in (root / pet_id).rglob("*")
                                        if f.is_file() and f.name != ".pack-receipt.json"),
        }
        assert controller.installed_sha256(pet_id, tier) == variant.sha256
        assert not controller.has_update(pet_id, tier)
        assert controller.installed_size_bytes(pet_id, tier) > 0
    assert not controller.has_any_update(pet_id)
    assert controller.updatable_pet_ids() == ()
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


def test_store_update_detection_without_receipt_or_catalog(controller):
    pet_id = "songyu"
    standard = _write_pack(controller.user_pets_root, pet_id)
    _write_pack(controller.hd_root, pet_id, hd=True)
    _write_pack(controller.user_pets_root, "customPet")
    sha256 = "ab" * 32
    assert controller.is_standard_installed(pet_id)
    assert not controller.has_any_update(pet_id)
    assert controller.updatable_pet_ids() == ()

    controller.catalog = (CloudPetEntry(pet_id, "宋玉", variants={
        "standard": CloudPackVariant("standard", sha256=sha256),
        "hd": CloudPackVariant("hd"),
    }),)
    assert controller.installed_sha256(pet_id) == ""
    assert controller.has_update(pet_id)
    assert not controller.has_update(pet_id, "hd")
    assert not controller.has_update(pet_id, "unknown-tier")
    assert controller.has_any_update(pet_id)
    assert controller.updatable_pet_ids() == (pet_id,)
    assert not controller.has_any_update("customPet")
    assert not controller.has_any_update("shiyi")

    receipt = standard / ".pack-receipt.json"
    receipt.write_text(json.dumps({"sha256": sha256.upper()}), encoding="utf-8")
    assert controller.installed_sha256(pet_id) == sha256
    assert not controller.has_any_update(pet_id)
    receipt.write_text("invalid JSON", encoding="utf-8")
    assert controller.installed_sha256(pet_id) == ""
    assert controller.has_any_update(pet_id)


def test_store_detects_and_replaces_published_revision(qtbot, controller, published_pet, backend, tmp_path):
    base_url, _ = backend
    pet_id, admin, _, _, metadata = published_pet
    operations = []
    controller.packInstalled.connect(
        lambda pid, tier: operations.append((tier, controller.task_for(pid).is_update))
    )
    controller.refresh_catalog()
    qtbot.waitUntil(lambda: controller.catalog_loaded, timeout=6000)
    with qtbot.waitSignal(controller.packInstalled, timeout=6000):
        assert controller.download_variant(pet_id, "standard")
    old_sha = controller.installed_sha256(pet_id)
    assert not controller.has_update(pet_id)

    source = _write_pack(tmp_path / "new-source", pet_id)
    manifest = source / "pet.json"
    new_definition = json.loads(manifest.read_text(encoding="utf-8"))
    new_definition["description"] = "新版标准资源包"
    manifest.write_text(json.dumps(new_definition, ensure_ascii=False), encoding="utf-8")
    payload = _archive(source)
    _json(base_url, "/admin/api/pet-store/upload/updated.zip", body=payload, method="PUT", opener=admin)
    standard = {**metadata["variants"]["standard"], "filename": "updated.zip", "version": "2.0.0"}
    _json(base_url, "/admin/api/pet-store/upsert",
          body={**metadata, "variants": {"standard": standard}}, opener=admin)
    controller.refresh_catalog()
    qtbot.waitUntil(lambda: controller.has_update(pet_id), timeout=6000)
    assert controller.installed_sha256(pet_id) == old_sha != _sha(payload)

    with qtbot.waitSignal(controller.packInstalled, timeout=6000):
        assert controller.download_variant(pet_id, "standard")
        variant = controller.entry_for(pet_id).variants["standard"]
        assert controller.task_for(pet_id).message == f"正在更新 南宫婉 {variant.label}…"
    target = controller.user_pets_root / pet_id
    assert json.loads((target / "pet.json").read_text(encoding="utf-8")) == new_definition
    receipt = json.loads((target / ".pack-receipt.json").read_text(encoding="utf-8"))
    assert valid_install_transaction_id(receipt.pop("transaction_id"))
    assert receipt == {
        "sha256": _sha(payload), "size_bytes": len(payload),
        "installed_size_bytes": sum(f.stat().st_size for f in target.rglob("*")
                                    if f.is_file() and f.name != ".pack-receipt.json"),
    }
    assert controller.updatable_pet_ids() == ()
    assert operations == [("standard", False), ("standard", True)]
    assert controller.task_for(pet_id).phase == "idle"
    assert not controller.task_for(pet_id).message
    assert not controller.task_for(pet_id).is_update


def test_explicit_store_hd_revision_is_used_by_both_controllers(
    qtbot, controller, published_pet, backend, tmp_path,
):
    base_url, _ = backend
    pet_id, admin, _, _, metadata = published_pet
    legacy = HdPackController(server_url=base_url, hd_root=controller.hd_root)
    controller.bind_hd_controller(legacy)
    try:
        legacy.refresh_catalog()
        controller.refresh_catalog()
        qtbot.waitUntil(lambda: legacy.catalog_loaded and controller.catalog_loaded, timeout=6000)
        original = legacy.entry_for(pet_id)
        assert original.download_url.startswith(f"{base_url}/downloads/hd-packs/")
        assert original.sha256 == controller.entry_for(pet_id).variants["hd"].sha256
        with qtbot.waitSignal(controller.packInstalled, timeout=6000):
            assert controller.download_variant(pet_id, "hd")
        assert not legacy.has_update(pet_id)

        payload = _archive(_write_pack(tmp_path / "revised-hd", pet_id, hd=True), extra=f"{pet_id}/revision")
        _json(base_url, "/admin/api/pet-store/upload/revised-hd.zip", body=payload, method="PUT", opener=admin)
        variants = {**metadata["variants"], "hd": {"filename": "revised-hd.zip", "version": "4.0.0"}}
        _json(base_url, "/admin/api/pet-store/upsert", body={**metadata, "variants": variants}, opener=admin)
        controller.refresh_catalog()
        qtbot.waitUntil(lambda: controller.has_update(pet_id, "hd"), timeout=6000)

        resolved = legacy.entry_for(pet_id)
        assert legacy.catalog == (resolved,)
        assert resolved.download_url == f"{base_url}/downloads/pet-store/revised-hd.zip"
        assert resolved.version == "4.0.0"
        assert resolved.sha256 == _sha(payload) != original.sha256
        assert legacy.has_update(pet_id)
        with qtbot.waitSignal(legacy.packInstalled, timeout=6000):
            assert legacy.download_pack(pet_id)

        assert legacy.installed_sha256(pet_id) == controller.installed_sha256(pet_id, "hd") == _sha(payload)
        assert legacy.updatable_pet_ids() == ()
        assert controller.updatable_pet_ids() == ()
    finally:
        legacy.shutdown()


def test_store_install_rejects_invalid_archive_hash_and_cancellation(backend, published_pet, tmp_path):
    base_url, _ = backend
    pet_id, admin, _, _, metadata = published_pet
    [entry] = fetch_pet_store_catalog(base_url)
    variant = entry.variants["standard"]
    target = tmp_path / "install"
    installed = download_and_install_store_pack(pet_id, variant, target)
    old_receipt = (installed / ".pack-receipt.json").read_bytes()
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
    previous_atlas = (installed / "spritesheet.webp").read_bytes()
    (pack / "spritesheet.webp").write_bytes(b"invalid image")
    broken = _archive(pack)
    with pytest.raises(ValueError, match="WebP"):
        download_and_install_store_pack(
            pet_id, replace(variant, sha256=_sha(broken), size_bytes=len(broken)), target,
            opener=lambda *args, **kwargs: io.BytesIO(broken),
        )
    assert list(target.iterdir()) == [installed]
    assert (installed / "spritesheet.webp").read_bytes() == previous_atlas
    assert (installed / ".pack-receipt.json").read_bytes() == old_receipt


def test_store_failed_directory_swap_restores_old_pack(backend, published_pet, tmp_path, monkeypatch):
    base_url, _ = backend
    pet_id, *_ = published_pet
    [entry] = fetch_pet_store_catalog(base_url)
    variant = entry.variants["standard"]
    root = tmp_path / "install"
    installed = download_and_install_store_pack(pet_id, variant, root)
    old_receipt = (installed / ".pack-receipt.json").read_bytes()
    old_file = installed / "old-pack-marker"
    old_file.write_bytes(b"old pack")
    replace_path = _pack_archive_io.durable_pack_replace

    def fail_staged_rename(path, target):
        if path.parent.name == "contents" and target == installed:
            assert not installed.exists()
            raise OSError("simulated swap failure")
        return replace_path(path, target)

    monkeypatch.setattr(_pack_archive_io, "durable_pack_replace", fail_staged_rename)
    with pytest.raises(OSError, match="simulated swap failure"):
        download_and_install_store_pack(pet_id, variant, root)
    assert old_file.read_bytes() == b"old pack"
    assert (installed / ".pack-receipt.json").read_bytes() == old_receipt
    assert list(root.iterdir()) == [installed]


@pytest.mark.parametrize("accept", [True, False])
def test_store_verifies_replacement_before_receipt_and_success(qtbot, controller, published_pet, accept):
    pet_id, *_ = published_pet
    controller.refresh_catalog()
    qtbot.waitUntil(lambda: controller.catalog_loaded, timeout=6000)
    variant = controller.entry_for(pet_id).variants["standard"]
    root = controller.user_pets_root
    target = download_and_install_store_pack(pet_id, variant, root)
    marker = target / "old-pack-marker"
    marker.write_bytes(b"old pack")
    old_receipt = (target / ".pack-receipt.json").read_bytes()
    gui_thread = threading.get_ident()
    verified, installed = [], []

    def verify(candidate_pet_id, tier, transaction):
        assert threading.get_ident() == gui_thread
        assert (candidate_pet_id, tier, transaction.directory) == (pet_id, "standard", target)
        assert controller.is_busy
        assert not installed
        assert not (target / ".pack-receipt.json").exists()
        assert not marker.exists()
        [previous] = root.glob(".previous-*")
        assert (previous / marker.name).read_bytes() == b"old pack"
        verified.append(pet_id)
        if not accept:
            raise ValueError("preview verification failed")
        transaction.commit()

    controller.file_access = PackFileAccess(controller)
    controller.install_verifier = verify
    controller.packInstalled.connect(
        lambda installed_pet, tier: installed.append((installed_pet, tier, controller.task_for(pet_id).install_verified))
    )
    assert controller.download_variant(pet_id, "standard")
    qtbot.waitUntil(lambda: not controller.is_busy, timeout=6000)
    assert verified == [pet_id]
    if accept:
        assert installed == [(pet_id, "standard", True)]
        assert controller.installed_sha256(pet_id) == variant.sha256
        assert not marker.exists()
    else:
        assert installed == []
        assert controller.task_for(pet_id).message == "preview verification failed"
        assert marker.read_bytes() == b"old pack"
        assert (target / ".pack-receipt.json").read_bytes() == old_receipt
    qtbot.waitUntil(lambda: list(root.iterdir()) == [target], timeout=6000)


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


def test_rescan_during_active_pack_swap_preserves_selection(qtbot, gallery_app, published_pet, monkeypatch):
    app = gallery_app
    store = app.pet_store
    pet_id, *_ = published_pet
    store.refresh_catalog()
    qtbot.waitUntil(lambda: store.catalog_loaded, timeout=6000)
    with qtbot.waitSignal(store.packInstalled, timeout=6000):
        assert store.download_variant(pet_id, "standard")
    app.dispatch_menu(MenuCommand("pet", pet_id))

    between_renames = threading.Event()
    reader_arrived = threading.Event()
    gui_thread = threading.get_ident()
    install_lock = hd_pack_service._PACK_INSTALL_LOCK
    rename = _pack_archive_io.durable_pack_replace
    target = store.user_pets_root / pet_id

    class ObservedLock:
        def __enter__(self):
            if threading.get_ident() == gui_thread and between_renames.is_set():
                reader_arrived.set()
            return install_lock.__enter__()

        def __exit__(self, *exc):
            return install_lock.__exit__(*exc)

    def pause_before_publish(path, destination):
        if destination == target and path.parent.name == "contents":
            between_renames.set()
            assert reader_arrived.wait(5)
        return rename(path, destination)

    monkeypatch.setattr(hd_pack_service, "_PACK_INSTALL_LOCK", ObservedLock())
    monkeypatch.setattr(_pack_archive_io, "durable_pack_replace", pause_before_publish)
    with qtbot.waitSignal(store.packInstalled, timeout=6000):
        assert store.download_variant(pet_id, "standard")
        qtbot.waitUntil(between_renames.is_set)
        try:
            app.dispatch_menu(MenuCommand("refresh_pets"))
            assert app.catalog.pet_id == app.settings_store.load().pet_id == pet_id
        finally:
            reader_arrived.set()


def test_hot_reload_restores_previous_pack_if_settings_save_fails(qtbot, gallery_app, published_pet, monkeypatch):
    app = gallery_app
    store = app.pet_store
    pet_id, *_ = published_pet
    store.refresh_catalog()
    qtbot.waitUntil(lambda: store.catalog_loaded, timeout=6000)
    with qtbot.waitSignal(store.packInstalled, timeout=6000):
        assert store.download_variant(pet_id, "standard")
    app.dispatch_menu(MenuCommand("pet", pet_id))
    settings = app.settings
    target = store.user_pets_root / pet_id
    marker = target / "old-pack-marker"
    marker.write_bytes(b"before update")
    old_receipt = (target / ".pack-receipt.json").read_bytes()
    save = app._save_settings
    attempts = []

    def fail_first_save(*args, **kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            assert not (target / ".pack-receipt.json").exists()
            assert not marker.exists()
            raise OSError("settings unavailable")
        return save(*args, **kwargs)

    monkeypatch.setattr(app, "_save_settings", fail_first_save)
    installed = []
    store.packInstalled.connect(lambda *args: installed.append(args))
    assert store.download_variant(pet_id, "standard")
    qtbot.waitUntil(lambda: not store.is_busy, timeout=6000)
    assert attempts and installed == []
    assert store.task_for(pet_id).message == "settings unavailable"
    assert marker.read_bytes() == b"before update"
    assert (target / ".pack-receipt.json").read_bytes() == old_receipt
    assert app.catalog.pet_id == pet_id
    assert app.catalog.manifest_path.parent == target
    assert app.settings == app.settings_store.load() == settings


def _write_revision_pack(root, pet_id, *, tier, revision):
    updated = revision == "new"
    manifest = dynamic_manifest(pet_id)
    manifest["pixelRatio"] = 2.0 if tier == "hd" else 1.0
    manifest["actions"]["hello"]["audio"] = "hello.wav"
    directory = write_manifest(root, manifest)
    sheet = QImage(8 * 192, 4 * 208, QImage.Format.Format_RGBA8888)
    sheet.fill(QColor("#255bd6" if updated else "#d6254b"))
    sheet.setPixelColor(0, 0, Qt.GlobalColor.transparent)
    assert sheet.save(str(directory / "spritesheet.webp"), "WEBP", 100)
    for filename in ("hello.wav", "voice_line.wav"):
        with wave.open(str(directory / filename), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            wav.writeframes((b"\x20\x01" if updated else b"\x10\x01") * 1600)
    voice = {"schemaVersion": 1, "clips": [{
        "id": "line", "file": "voice_line.wav", "category": "greeting",
        "text": "更新后的语音" if updated else "原来的语音", "durationMs": 200,
    }]}
    (directory / "voice.json").write_text(json.dumps(voice, ensure_ascii=False), encoding="utf-8")
    if not updated:
        (directory / "old-only").write_bytes(b"old pack")
    return directory


class _HeldAudioEffect(QObject):
    def __init__(self, parent):
        super().__init__(parent)
        self.file = None

    def setSource(self, source):
        if self.file is not None:
            self.file.close()
        self.file = Path(source.toLocalFile()).open("rb") if not source.isEmpty() else None

    def stop(self):
        pass


class _HeldVoicePlayback:
    def __init__(self):
        self.file = None

    def play(self, path, **kwargs):
        self.file = path.open("rb")
        return 1

    def release_media(self):
        if self.file is not None:
            self.file.close()
            self.file = None


@pytest.mark.parametrize(("tier", "page", "enabled"), [
    ("standard", "gallery", False),
    ("hd", "gallery", True),
    ("hd", "updates_feedback", True),
    ("hd", "gallery", False),
], ids=["standard", "gallery-hd", "updates-hd", "disabled-hd"])
def test_cloud_update_button_reloads_active_pack(
    qtbot, gallery_app, published_pet, backend, tmp_path, monkeypatch, request, tier, page, enabled,
):
    app = gallery_app
    app.start()
    store, hd = app.pet_store, app.hd_packs
    pet_id, admin, _, _, metadata = published_pet
    base_url, server = backend
    thumbnails = tmp_path / "local-thumbnails"
    monkeypatch.setattr(app.pet_registry, "_preview_cache_dir", thumbnails)
    monkeypatch.setattr(audio_player, "QSoundEffect", _HeldAudioEffect)
    monkeypatch.setattr(app._audio_player, "_backend_available", True)
    voice_playback = _HeldVoicePlayback()
    request.addfinalizer(voice_playback.release_media)
    monkeypatch.setattr(app.voice, "_player", voice_playback)

    def publish(directory, variant, revision):
        payload = _archive(directory)
        filename = f"{variant}-{revision}.zip"
        if variant == "hd":
            (server.hd_packs.hd_dir / filename).write_bytes(payload)
            server.hd_packs.upsert_pack({
                "pet_id": pet_id, "display_name": "南宫婉", "filename": filename,
                "sha256": _sha(payload), "fps": 24,
            }, base_url)
        else:
            _json(base_url, f"/admin/api/pet-store/upload/{filename}",
                  body=payload, method="PUT", opener=admin)
            variants = {"standard": {**metadata["variants"]["standard"], "filename": filename}}
            _json(base_url, "/admin/api/pet-store/upsert", body={**metadata, "variants": variants}, opener=admin)
        return payload

    old_standard = _write_revision_pack(tmp_path / "standard-old", pet_id, tier="standard", revision="old")
    publish(old_standard, "standard", "old")
    if tier == "hd":
        old_hd = _write_revision_pack(tmp_path / "hd-old", pet_id, tier="hd", revision="old")
        publish(old_hd, "hd", "old")
    store.refresh_catalog()
    qtbot.waitUntil(lambda: store.catalog_loaded, timeout=6000)

    with qtbot.waitSignal(store.packInstalled, timeout=6000):
        assert store.download_variant(pet_id, "standard")
    app.dispatch_menu(MenuCommand("pet", pet_id))
    if tier == "hd":
        with qtbot.waitSignal(store.packInstalled, timeout=6000):
            assert store.download_variant(pet_id, "hd")
        if not enabled:
            app.dispatch_menu(MenuCommand("hd_pack_mode", False, pet_id))
    assert app.catalog.pet_id == pet_id and app.catalog.is_hd_pack == enabled
    assert (pet_id in app.settings.hd_pack_pets) == enabled
    app.tuning.edit(pet_id, action_weights={"hello": 47})
    app.dispatch_menu(MenuCommand("voice_volume", 0.42))
    settings = app.settings
    assert settings.overrides_for(pet_id).action_weights == {"hello": 47}

    def rendered_colors():
        avatar = app.pet_registry.snapshot.previews.get(pet_id).avatar
        body = app.window.current_frame.body_image
        return tuple(image.pixelColor(image.width() // 2, image.height() // 2) for image in (avatar, body))

    before_colors = rendered_colors()
    assert all(color.red() > color.blue() for color in before_colors)
    cached = thumbnails / f"{_sha(pet_id.encode())}.png"
    before_thumb = cached.read_bytes()
    before_catalog = app.catalog
    action_path = before_catalog.manifest_path.parent / "hello.wav"
    qtbot.waitUntil(lambda: action_path in app._audio_player._wav_effects)
    before_action_file = app._audio_player._wav_effects[action_path].file
    app.dispatch_menu(MenuCommand("speak", "line"))
    before_voice_file = voice_playback.file
    assert app.voice.busy and app.voice._bubble._text == "原来的语音"
    assert before_voice_file is not None and not before_voice_file.closed

    source = _write_revision_pack(tmp_path / "new-pack", pet_id, tier=tier, revision="new")
    payload = publish(source, tier, "new")
    hub = app.ui.open_hub(page)
    if page == "gallery":
        _click(qtbot, hub, f"pet_{pet_id}")
    for controller in (store, hd):
        controller.refresh_catalog()
    button_prefix = "updatesHdUpdate" if page == "updates_feedback" else (
        "galleryHdUpdate" if tier == "hd" else "galleryStandardUpdate"
    )
    update_button = f"{button_prefix}_{pet_id}"
    qtbot.waitUntil(
        lambda: not (store.catalog_loading or hd.catalog_loading)
        and hub.page.findChild(QAbstractButton, update_button) is not None,
        timeout=6000,
    )
    gui_thread = threading.get_ident()
    decodes = []
    decode = _animation_atlas._decode_atlas_image

    def record_decode(atlas, dimensions):
        decodes.append((atlas.path, threading.get_ident()))
        return decode(atlas, dimensions)

    monkeypatch.setattr(_animation_atlas, "_decode_atlas_image", record_decode)
    with qtbot.waitSignal((hd if page == "updates_feedback" else store).packInstalled, timeout=6000):
        _click(qtbot, hub, update_button)

    target = (store.hd_root if tier == "hd" else store.user_pets_root) / pet_id
    assert not (target / "old-only").exists()
    receipt = json.loads((target / ".pack-receipt.json").read_text(encoding="utf-8"))
    assert valid_install_transaction_id(receipt.pop("transaction_id"))
    assert receipt == {
        "sha256": _sha(payload), "size_bytes": len(payload),
        "installed_size_bytes": sum(f.stat().st_size for f in target.rglob("*")
                                    if f.is_file() and f.name != ".pack-receipt.json"),
    }
    for filename in ("spritesheet.webp", "hello.wav", "voice_line.wav"):
        assert (target / filename).read_bytes() == (source / filename).read_bytes()
    assert not store.has_any_update(pet_id)
    assert not hd.has_update(pet_id)
    assert hub.page.findChild(QAbstractButton, update_button) is None
    assert app.settings == app.settings_store.load() == settings
    assert app.catalog.pet_id == pet_id and app.catalog.is_hd_pack == enabled
    expected_decodes = [app.catalog.manifest_path.with_name("spritesheet.webp")]
    if tier == "hd" and not enabled:
        expected_decodes.append(target / "spritesheet.webp")
    assert {path for path, _ in decodes}.issuperset(expected_decodes)
    assert all(thread != gui_thread for _, thread in decodes)

    if tier == "hd" and not enabled:
        assert rendered_colors() == before_colors
        assert cached.read_bytes() == before_thumb
        return

    assert app.catalog is not before_catalog
    assert all(color.blue() > color.red() for color in rendered_colors())
    assert cached.read_bytes() != before_thumb
    assert before_action_file.closed
    qtbot.waitUntil(lambda: action_path in app._audio_player._wav_effects)
    updated_action_file = app._audio_player._wav_effects[action_path].file
    assert updated_action_file.read() == (source / "hello.wav").read_bytes()
    assert before_voice_file.closed and not app.voice.busy
    app.dispatch_menu(MenuCommand("speak", "line"))
    assert app.voice.busy and app.voice._bubble._text == "更新后的语音"
    assert voice_playback.file.read() == (source / "voice_line.wav").read_bytes()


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
    assert app.pet_store.is_standard_installed(pet_id)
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



@pytest.mark.parametrize("tier", ["standard", "uhd"])
def test_v01_store_download_preserves_modified_predecessor(qtbot, tmp_path, backend, published_pet, tier):
    from test_hd_packs import _assert_download_reinstall_preserves_predecessor

    base_url, _ = backend
    pet_id, admin, _, _, metadata = published_pet
    if tier == "uhd":
        filename = "nangongwan-uhd.zip"
        payload = _archive(_write_pack(tmp_path / "uhd-source", pet_id, hd=True))
        _json(base_url, f"/admin/api/pet-store/upload/{filename}", body=payload, method="PUT", opener=admin)
        variants = {**metadata["variants"], "uhd": {"filename": filename, "fps": 60, "pixel_ratio": 2.0}}
        assert _json(base_url, "/admin/api/pet-store/upsert",
                     body={**metadata, "variants": variants}, opener=admin)["ok"]
    [entry] = fetch_pet_store_catalog(base_url)
    variant = entry.variants[tier]
    storage = tmp_path / "storage"
    root = storage / ("pets" if tier == "standard" else "uhd-packs")
    _assert_download_reinstall_preserves_predecessor(
        qtbot, storage, lambda: download_and_install_store_pack(pet_id, variant, root),
        "spritesheet.webp", variant.sha256,
    )
