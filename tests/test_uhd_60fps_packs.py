"""Targeted unit and UI integration tests for native 60 FPS packs and dual HD/UHD tiers."""

from __future__ import annotations

import hashlib
import http.cookiejar
import io
import json
from pathlib import Path
import sys
import threading
import urllib.request
import zipfile

from jsonschema import Draft202012Validator
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QAbstractButton

from app_support import FakeHook, FakeStartup, FakeTray
from pack_support import dynamic_manifest, write_fixture_atlases, write_manifest
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.pet_store_service import (
    CloudPackVariant,
    CloudPetEntry,
    PetStoreController,
    _parse_variant,
    fetch_pet_store_catalog,
)
from shiyi_desktop_pet.settings import AppSettings, SettingsStore
from shiyi_desktop_pet.ui.state import capabilities
from tools import build_hd_packs, build_pet_store_packs
from tools.pet_pipeline.spec import ActionSpec, FormTransitionEffectSpec, PetSpec

_SERVER_PARENT = Path(__file__).resolve().parents[1] / "server"
if str(_SERVER_PARENT) not in sys.path:
    sys.path.insert(0, str(_SERVER_PARENT))

from desktop_companion_server.app import ServerConfig, create_server


def _write_tier_pack(root: Path, pet_id: str, *, pixel_ratio: float = 1.0, frame_ms: int = 100) -> Path:
    manifest = dynamic_manifest(pet_id)
    if pixel_ratio != 1.0:
        manifest["pixelRatio"] = pixel_ratio
    for action in manifest["actions"].values():
        if "frameMs" in action:
            action["frameMs"] = frame_ms
    directory = write_manifest(root, manifest)
    write_fixture_atlases(directory, manifest)
    return directory


def _archive(directory: Path) -> bytes:
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        for path in sorted(directory.iterdir()):
            archive.write(path, f"{directory.name}/{path.name}")
    return payload.getvalue()


@pytest.fixture
def mapped_hd_archive(tmp_path):
    from PIL import Image

    manifest = dynamic_manifest("mappedPet")
    manifest["pixelRatio"] = 2
    for action in manifest["actions"].values():
        for layer in action["layers"]:
            layer.update(anchorX=16, anchorY=32)
    manifest["atlases"]["character"].update(cellWidth=32, cellHeight=32)
    rest = manifest["actions"]["rest"]
    body = {**rest["layers"][0], "startColumn": 2, "frameMap": [26, 1, 3, 1] * 6}
    overlay = {**body, "hitTest": False, "frameMap": [None, 1, 20, 1] * 6}
    skipped = {**overlay, "frameMap": [None, 1] * 12}
    rest.update(frameCount=24, frameMs=42, layers=[body, overlay, skipped])

    directory = write_manifest(tmp_path, manifest)
    sheet = Image.new("RGBA", (8 * 32, 4 * 32))
    colors = {28: "red", 5: "blue", 22: "lime"}
    for index in range(32):
        row, col = divmod(index, 8)
        x, y = 32 * col, 32 * row
        sheet.paste(colors.get(index, "white"), (x + 4, y + 4, x + 28, y + 28))
    sheet.save(directory / "spritesheet.webp", lossless=True)
    source = tmp_path / "source-hd.zip"
    source.write_bytes(_archive(directory))
    return source


def test_standard_from_hd_compacts_referenced_cells_and_preserves_nulls(qapp, tmp_path, mapped_hd_archive):
    from PIL import Image
    from tools.build_standard_from_hd import build_standard_from_hd

    destination = tmp_path / "standard.zip"
    build_standard_from_hd("mappedPet", mapped_hd_archive, destination, version="1.0.0", display_name="Mapped")
    with zipfile.ZipFile(destination) as archive:
        manifest = json.loads(archive.read("mappedPet/pet.json"))
        rest = manifest["actions"]["rest"]
        assert (rest["frameCount"], rest["frameMs"]) == (12, 84)
        body, overlay, skipped = rest["layers"]
        assert body["frameMap"] == [0, 1] * 6
        assert overlay["frameMap"] == [None, 0] * 6
        assert skipped["frameMap"] == [None] * 12

        for layer, channels in ((body, (0, 2)), (overlay, (1,))):
            atlas = manifest["atlases"][layer["atlas"]]
            assert (atlas["cellWidth"], atlas["cellHeight"]) == (16, 16)
            with Image.open(io.BytesIO(archive.read(f"mappedPet/{atlas['path']}"))) as sheet:
                columns = sheet.width // 16
                for offset, channel in enumerate(channels):
                    row, col = divmod(layer["row"] * columns + layer["startColumn"] + offset, columns)
                    pixel = sheet.getpixel((col * 16 + 8, row * 16 + 8))
                    assert pixel[3] == 255
                    assert pixel[channel] > 200
                    assert all(pixel[other] < 50 for other in range(3) if other != channel)


def test_standard_from_hd_validates_staged_zip_before_replacing_healthy_output(
    qapp, tmp_path, mapped_hd_archive, monkeypatch,
):
    from tools import build_standard_from_hd as builder

    destination = tmp_path / "standard.zip"
    options = {"version": "1.0.0", "display_name": "Mapped"}
    metadata = builder.build_standard_from_hd("mappedPet", mapped_hd_archive, destination, **options)
    original = destination.read_bytes()
    assert metadata["sha256"] == hashlib.sha256(original).hexdigest()
    validated = []

    def reject_staged_zip(path, pet_id):
        validated.append(path)
        assert pet_id == "mappedPet"
        assert path.name == "standard.zip.tmp"
        assert destination.read_bytes() == original
        with zipfile.ZipFile(path) as archive:
            assert archive.testzip() is None
        raise ValueError("rejected staged archive")

    monkeypatch.setattr(builder, "_validate_zip", reject_staged_zip)
    with pytest.raises(ValueError, match="rejected staged archive"):
        builder.build_standard_from_hd("mappedPet", mapped_hd_archive, destination, **options)
    assert destination.read_bytes() == original
    assert len(validated) == 1
    assert not validated[0].exists()


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _http_json(base_url: str, path: str, *, body=None, method: str | None = None, opener=None):
    headers = {}
    if isinstance(body, dict):
        body = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base_url + path, data=body, headers=headers, method=method)
    with (opener.open if opener else urllib.request.urlopen)(request, timeout=5) as response:
        return json.load(response)


def _click(qtbot, hub, name: str) -> None:
    button = hub.page.findChild(QAbstractButton, name)
    assert button is not None, name
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)


@pytest.mark.parametrize(("frame_count", "strip_count"), [(480, 30), (1200, 150)])
def test_60fps_long_manifest_validates_and_loads_in_registry_and_catalog(
    qapp, repo_root: Path, tmp_path: Path, frame_count: int, strip_count: int
):
    pack = tmp_path / "fastPet"
    pack.mkdir()
    strip_names = [f"sheet_r{row:03d}.webp" for row in range(strip_count)]
    for idx, name in enumerate(strip_names):
        img = QImage(16 * 8, 8, QImage.Format.Format_RGBA8888)
        img.fill(QColor(30 + (idx * 7) % 200, 140, 220, 255))
        img.setPixelColor(0, 0, QColor(0, 0, 0, 0))
        assert img.save(str(pack / name), "WEBP", 100)

    manifest = {
        "spriteVersionNumber": 4,
        "id": "fastPet",
        "displayName": "极速灵伴",
        "description": f"60 FPS {frame_count}-frame manifest test",
        "pixelRatio": 2.0,
        "iconFrame": {"atlas": "main", "row": 0, "column": 0},
        "defaultForm": "default",
        "atlases": {
            "main": {
                "path": strip_names[0],
                "cellWidth": 8,
                "cellHeight": 8,
                "rowStrips": strip_names,
            }
        },
        "actions": {
            "idle": {
                "label": "极速待机",
                "role": "idle",
                "frameCount": frame_count,
                "frameMs": 16,
                "loop": True,
                "layers": [
                    {
                        "atlas": "main",
                        "row": 0,
                        "startColumn": 0,
                        "anchorX": 4,
                        "anchorY": 8,
                        "hitTest": True,
                    }
                ],
            },
            "moveRight": {
                "label": "右移",
                "role": "move",
                "direction": "right",
                "frameCount": 16,
                "frameMs": 16,
                "loop": True,
                "layers": [
                    {
                        "atlas": "main",
                        "row": 0,
                        "startColumn": 0,
                        "anchorX": 4,
                        "anchorY": 8,
                        "hitTest": True,
                    }
                ],
            },
            "moveLeft": {
                "label": "左移",
                "role": "move",
                "direction": "left",
                "mirrorOf": "moveRight",
                "frameCount": 16,
                "frameMs": 16,
                "loop": True,
                "layers": [
                    {
                        "atlas": "main",
                        "row": 0,
                        "startColumn": 0,
                        "anchorX": 4,
                        "anchorY": 8,
                        "hitTest": True,
                    }
                ],
            },
            "wave": {
                "label": "挥手",
                "role": "interaction",
                "frameCount": 16,
                "frameDurations": [16] * 16,
                "loop": False,
                "layers": [
                    {
                        "atlas": "main",
                        "row": 0,
                        "startColumn": 0,
                        "anchorX": 4,
                        "anchorY": 8,
                        "hitTest": True,
                    }
                ],
            },
        },
        "forms": {
            "default": {
                "label": "常服",
                "idleAction": "idle",
                "moveRightAction": "moveRight",
                "moveLeftAction": "moveLeft",
                "representativeAction": "idle",
                "interactionActions": ["wave"],
            }
        },
    }
    first_frame_ms = 16
    if frame_count == 1200:
        idle = manifest["actions"]["idle"]
        del idle["frameMs"]
        idle["frameDurations"] = [17, 17, 16] * 400
        idle["layers"][0]["frameMap"] = list(range(1, 2400, 2))
        first_frame_ms = 17

    schema = json.loads((repo_root / "schemas" / "pet-pack.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(manifest)

    (pack / "pet.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    snapshot = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition).refresh()
    assert snapshot.issues == ()
    definition = snapshot.by_id("fastPet")
    assert definition is not None
    catalog = AnimationCatalog.load_definition(definition)
    spec = catalog.spec("idle")
    assert spec.frame_count == frame_count
    assert spec.frame_ms == first_frame_ms
    assert spec.ms_until_next_frame(0) == first_frame_ms
    assert spec.ms_until_next_frame(first_frame_ms - 1) == 1
    if frame_count == 1200:
        assert spec.cycle_ms == 20_000
        assert spec.frame_index_at(19_999) == 1199
        assert spec.ms_until_next_frame(19_999) == 1
    last_frame = catalog.rendered_frame("idle", frame_count - 1)
    assert last_frame.image.width() == 8 and last_frame.image.height() == 8
    last_strip = QImage(str(pack / strip_names[-1]))
    assert last_frame.image.pixelColor(7, 4) == last_strip.pixelColor(127, 4)


def test_uhd_pack_pets_setting_round_trip(tmp_path: Path):
    store = SettingsStore(tmp_path / "settings.ini")
    assert store.load().uhd_pack_pets == frozenset()
    store.save(
        AppSettings(
            hd_pack_pets=frozenset({"songyu", " ziling "}),
            uhd_pack_pets=frozenset({"nangongwan3d", "ziling", "../invalid"}),
        )
    )
    loaded = store.load()
    assert loaded.hd_pack_pets == frozenset({"songyu"})
    assert loaded.uhd_pack_pets == frozenset({"nangongwan3d", "ziling"})


def test_pet_registry_overlay_priority_uhd_over_hd_over_standard(tmp_path: Path):
    bundled, user, hd, uhd = (tmp_path / name for name in ("bundled", "user", "hd", "uhd"))
    _write_tier_pack(bundled, "shiyi")
    std_dir = _write_tier_pack(user, "nangongwan", pixel_ratio=1.0, frame_ms=100)
    hd_dir = _write_tier_pack(hd, "nangongwan", pixel_ratio=1.5, frame_ms=42)
    uhd_dir = _write_tier_pack(uhd, "nangongwan", pixel_ratio=2.0, frame_ms=16)

    hd_enabled: set[str] = set()
    uhd_enabled: set[str] = set()
    registry = PetRegistry(
        bundled,
        user,
        hd_root=hd,
        hd_enabled_supplier=lambda: frozenset(hd_enabled),
        uhd_root=uhd,
        uhd_enabled_supplier=lambda: frozenset(uhd_enabled),
    )

    # Neither HD nor UHD enabled -> standard
    pet = registry.refresh().by_id("nangongwan")
    assert pet is not None
    assert pet.pack_tier == "standard" and not pet.is_hd_pack
    assert pet.manifest_path.parent == std_dir
    assert "母带" not in capabilities(pet) and "原画" not in capabilities(pet)

    # HD enabled -> hd
    hd_enabled.add("nangongwan")
    pet = registry.refresh().by_id("nangongwan")
    assert pet.pack_tier == "hd" and pet.is_hd_pack
    assert pet.manifest_path.parent == hd_dir
    assert "原画" in capabilities(pet)

    # Both HD and UHD enabled -> uhd takes precedence over hd
    uhd_enabled.add("nangongwan")
    pet = registry.refresh().by_id("nangongwan")
    assert pet.pack_tier == "uhd" and pet.is_hd_pack
    assert pet.manifest_path.parent == uhd_dir
    assert "母带" in capabilities(pet)

    # Corrupt UHD -> falls back cleanly to HD
    (uhd_dir / "pet.json").write_text("{}", encoding="utf-8")
    pet = registry.refresh().by_id("nangongwan")
    assert pet.pack_tier == "hd" and pet.manifest_path.parent == hd_dir


def test_store_variant_parsing_and_controller_uhd_lifecycle(qapp, qtbot, tmp_path: Path):
    variant = _parse_variant(
        "uhd",
        {"download_url": "/downloads/pet-store/pet-uhd.zip", "sha256": "a" * 64},
        "https://example.invalid",
    )
    assert variant is not None
    assert variant.tier == "uhd"
    assert variant.label == "母带"
    assert variant.fps == 60
    assert variant.pixel_ratio == 2.0

    server = create_server(
        ServerConfig(
            host="127.0.0.1",
            port=0,
            data_dir=tmp_path / "server",
            admin_password="uhd-test-password",
            session_secret="d" * 64,
        )
    )
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        assert _http_json(
            base_url, "/admin/login", body={"password": "uhd-test-password"}, opener=opener
        )["ok"]

        pet_id = "nangongwan"
        std_zip = _archive(_write_tier_pack(tmp_path / "src-std", pet_id, pixel_ratio=1.0, frame_ms=100))
        hd_zip = _archive(_write_tier_pack(tmp_path / "src-hd", pet_id, pixel_ratio=1.5, frame_ms=42))
        uhd_zip = _archive(_write_tier_pack(tmp_path / "src-uhd", pet_id, pixel_ratio=2.0, frame_ms=16))

        for name, payload in (
            ("ngw-std.zip", std_zip),
            ("ngw-hd.zip", hd_zip),
            ("ngw-uhd.zip", uhd_zip),
        ):
            _http_json(
                base_url, f"/admin/api/pet-store/upload/{name}",
                body=payload, method="PUT", opener=opener,
            )

        assert _http_json(
            base_url,
            "/admin/api/pet-store/upsert",
            body={
                "pet_id": pet_id,
                "display_name": "南宫婉",
                "description": "三档画质测试",
                "variants": {
                    "standard": {"filename": "ngw-std.zip", "fps": 12, "pixel_ratio": 1.0},
                    "hd": {"filename": "ngw-hd.zip", "fps": 24, "pixel_ratio": 1.5},
                    "uhd": {"filename": "ngw-uhd.zip", "fps": 60, "pixel_ratio": 2.0},
                },
            },
            opener=opener,
        )["ok"]

        [entry] = fetch_pet_store_catalog(base_url)
        assert entry.variants.keys() == {"standard", "hd", "uhd"}
        assert entry.variants["uhd"].fps == 60
        assert entry.variants["uhd"].pixel_ratio == 2.0

        store = PetStoreController(
            server_url=base_url,
            user_pets_root=tmp_path / "pets",
            hd_root=tmp_path / "hd-packs",
        )
        assert store.uhd_root == tmp_path / "uhd-packs"
        try:
            store.refresh_catalog()
            qtbot.waitUntil(lambda: store.catalog_loaded, timeout=6000)

            for tier in ("standard", "hd", "uhd"):
                with qtbot.waitSignal(store.packInstalled, timeout=6000) as installed:
                    assert store.download_variant(pet_id, tier)
                assert installed.args == [pet_id, tier]

            assert store.is_standard_installed(pet_id)
            assert store.is_hd_installed(pet_id)
            assert store.is_uhd_installed(pet_id)
            assert not store.has_any_update(pet_id)

            # Mutating UHD receipt sha triggers update detection
            (store.uhd_root / pet_id / ".pack-receipt.json").write_text(
                json.dumps({"sha256": "0" * 64}), encoding="utf-8"
            )
            assert store.has_update(pet_id, "uhd")
            assert store.has_any_update(pet_id)

            assert store.remove_variant(pet_id, "uhd")
            assert not store.is_uhd_installed(pet_id)
            assert store.is_hd_installed(pet_id)

            # Re-install UHD then test remove_pet wipes all three roots
            with qtbot.waitSignal(store.packInstalled, timeout=6000):
                assert store.download_variant(pet_id, "uhd")
            assert store.is_uhd_installed(pet_id)
            assert store.remove_pet(pet_id)
            assert not store.is_uhd_installed(pet_id)
            assert not store.is_hd_installed(pet_id)
            assert not store.is_standard_installed(pet_id)
        finally:
            store.shutdown()
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


@pytest.mark.parametrize("corrupt_hd", [False, True])
def test_app_and_gallery_switch_standard_hd_uhd_and_remove(qapp, qtbot, tmp_path: Path, corrupt_hd):
    bundled = tmp_path / "bundled"
    user_pets = tmp_path / "pets"
    hd_root = tmp_path / "hd-packs"
    uhd_root = tmp_path / "uhd-packs"
    _write_tier_pack(bundled, "shiyi", pixel_ratio=1.0, frame_ms=100)
    _write_tier_pack(user_pets, "nangongwan", pixel_ratio=1.0, frame_ms=100)
    _write_tier_pack(hd_root, "nangongwan", pixel_ratio=1.5, frame_ms=42)
    _write_tier_pack(uhd_root, "nangongwan", pixel_ratio=2.0, frame_ms=16)

    settings_store = SettingsStore(tmp_path / "settings.ini")
    settings_store.save(AppSettings(pet_id="nangongwan"))
    holder: dict[str, DesktopPetApplication] = {}
    registry = PetRegistry(
        bundled,
        user_pets,
        validator=AnimationCatalog.load_definition,
        hd_root=hd_root,
        hd_enabled_supplier=lambda: holder["app"].settings.hd_pack_pets if "app" in holder else frozenset(),
        uhd_root=uhd_root,
        uhd_enabled_supplier=lambda: holder["app"].settings.uhd_pack_pets if "app" in holder else frozenset(),
    )
    pet_store = PetStoreController(
        user_pets_root=user_pets,
        hd_root=hd_root,
        uhd_root=uhd_root,
    )
    pet_store.catalog = (
        CloudPetEntry(
            pet_id="nangongwan",
            display_name="南宫婉",
            variants={
                "standard": CloudPackVariant("standard", fps=12, pixel_ratio=1.0),
                "hd": CloudPackVariant("hd", fps=24, pixel_ratio=1.5),
                "uhd": CloudPackVariant("uhd", fps=60, pixel_ratio=2.0),
            },
        ),
    )
    app = DesktopPetApplication(
        qapp,
        settings_store=settings_store,
        startup_manager=FakeStartup(),
        hook_factory=FakeHook,
        tray_factory=FakeTray,
        pet_registry=registry,
        pet_store_controller=pet_store,
        auto_check_updates=False,
    )
    holder["app"] = app
    try:
        assert app.catalog.pet_id == "nangongwan"
        assert app.catalog.pack_tier == "standard"
        assert app.catalog.pixel_ratio == 1.0

        # Switch via hd_pack_mode (str) and pack_tier_mode
        app.dispatch_menu(MenuCommand("hd_pack_mode", "uhd", "nangongwan"))
        assert app.catalog.pack_tier == "uhd" and app.catalog.is_hd_pack
        assert app.catalog.pixel_ratio == 2.0
        assert "nangongwan" in app.settings.uhd_pack_pets
        assert "nangongwan" not in app.settings.hd_pack_pets

        app.dispatch_menu(MenuCommand("hd_pack_mode", True, "nangongwan"))
        assert app.catalog.pack_tier == "hd" and app.catalog.is_hd_pack
        assert app.catalog.pixel_ratio == 1.5
        assert "nangongwan" in app.settings.hd_pack_pets
        assert "nangongwan" not in app.settings.uhd_pack_pets

        app.dispatch_menu(MenuCommand("hd_pack_mode", False, "nangongwan"))
        assert app.catalog.pack_tier == "standard" and not app.catalog.is_hd_pack
        assert app.catalog.pixel_ratio == 1.0

        # Gallery UI displays all 3 segmented options + UHD/HD remove buttons
        hub = app.ui.open_hub("gallery")
        assert hub.page.findChild(QAbstractButton, "gallery_hd_mode_nangongwan_default") is not None
        assert hub.page.findChild(QAbstractButton, "gallery_hd_mode_nangongwan_hd") is not None
        assert hub.page.findChild(QAbstractButton, "gallery_hd_mode_nangongwan_uhd") is not None
        assert hub.page.findChild(QAbstractButton, "galleryUhdRemove_nangongwan") is not None
        assert hub.page.findChild(QAbstractButton, "galleryHdRemove_nangongwan") is not None

        # Click UHD pill in Gallery UI
        _click(qtbot, hub, "gallery_hd_mode_nangongwan_uhd")
        assert app.catalog.pack_tier == "uhd" and app.catalog.pixel_ratio == 2.0

        if corrupt_hd:
            (hd_root / "nangongwan" / "pet.json").write_bytes(b"invalid")

        # Confirm deletion, then select the first loadable fallback.
        _click(qtbot, hub, "galleryUhdRemove_nangongwan")
        assert app.catalog.pack_tier == "uhd"
        _click(qtbot, hub, "galleryUhdRemove_nangongwan")
        assert app.catalog.pack_tier == ("standard" if corrupt_hd else "hd")
        assert app.catalog.pixel_ratio == (1.0 if corrupt_hd else 1.5)
        assert not (uhd_root / "nangongwan").exists()
        assert "nangongwan" not in app.settings.uhd_pack_pets
        assert ("nangongwan" in app.settings.hd_pack_pets) == (not corrupt_hd)
        assert hub.page.findChild(QAbstractButton, "galleryUhdDownload_nangongwan") is not None
    finally:
        app.shutdown()
        app.window.close()


def test_remove_active_standard_falls_back_to_healthy_hd_when_uhd_is_corrupt(qapp, tmp_path):
    pet_id = "cloudtest"
    bundled = tmp_path / "bundled"
    user_pets = tmp_path / "pets"
    hd_root = tmp_path / "hd-packs"
    uhd_root = tmp_path / "uhd-packs"
    _write_tier_pack(bundled, "shiyi")
    standard = _write_tier_pack(user_pets, pet_id)
    hd = _write_tier_pack(hd_root, pet_id, pixel_ratio=1.5)
    uhd = _write_tier_pack(uhd_root, pet_id, pixel_ratio=2.0)
    (uhd / "pet.json").write_bytes(b"invalid")
    settings_store = SettingsStore(tmp_path / "settings.ini")
    settings_store.save(AppSettings(pet_id=pet_id))
    registry = PetRegistry(
        bundled, user_pets, validator=AnimationCatalog.load_definition,
        hd_root=hd_root, uhd_root=uhd_root,
    )
    app = DesktopPetApplication(
        qapp, settings_store=settings_store, startup_manager=FakeStartup(),
        hook_factory=FakeHook, tray_factory=FakeTray, pet_registry=registry,
        auto_check_updates=False,
    )
    try:
        assert (app.catalog.pet_id, app.catalog.pack_tier) == (pet_id, "standard")
        assert app.pet_store.is_uhd_installed(pet_id)

        app.dispatch_menu(MenuCommand("store_remove_variant", "standard", pet_id))

        assert (app.catalog.pet_id, app.catalog.pack_tier, app.catalog.pixel_ratio) == (pet_id, "hd", 1.5)
        assert app.settings.hd_pack_pets == frozenset({pet_id})
        assert not app.settings.uhd_pack_pets
        assert not standard.exists()
        assert hd.is_dir() and uhd.is_dir()
    finally:
        app.shutdown()
        app.window.close()


def test_pipeline_and_builder_60fps_uhd_support(tmp_path: Path, monkeypatch):
    # Spec accepts swap_frame up to 599
    spec = PetSpec(
        pet_id="fastPet",
        display_name="Fast Pet",
        description="",
        base_dir=tmp_path,
        output_dir=tmp_path / "out",
        cache_dir=tmp_path / "cache",
        reference_image=None,
        actions=(ActionSpec(name="fx", label="FX", role="interaction", frame_count=600, frame_ms=16),),
        form_transition_effect=FormTransitionEffectSpec(action="fx", swap_frame=599),
    )
    assert spec.form_transition_effect.swap_frame == 599

    # build_hd_packs expands sample_frames down to 16ms without clamping to 33ms
    samples = [0, 10, 20, 30, 40, 50]
    expanded, new_ms = build_hd_packs._expand_sample_frames(samples, old_ms=160, target_ms=17, max_frames=300)
    assert len(expanded) == 51
    assert new_ms == 19 < 33

    # nangongwan3d exists in both HD and UHD profiles
    assert "nangongwan3d" in build_hd_packs.HD_PROFILES
    assert "nangongwan3d" in build_hd_packs.UHD_PROFILES
    assert build_hd_packs.UHD_PROFILES["nangongwan3d"]["fps"] == 60
    assert build_hd_packs.UHD_PROFILES["nangongwan3d"]["row_strips"] is True

    # package_hd_zip(..., tier="uhd") + build_pet_store_packs with uhd_artifacts
    pet_id = "nangongwan3d"
    pkg_pets = tmp_path / "package" / "resources" / "pets"
    std_dir = _write_tier_pack(pkg_pets, pet_id, pixel_ratio=1.0, frame_ms=100)
    uhd_dir = _write_tier_pack(tmp_path / "uhd_src", pet_id, pixel_ratio=3.0, frame_ms=42)

    monkeypatch.setattr(build_hd_packs, "REPO_ROOT", tmp_path)
    meta = build_hd_packs.package_hd_zip(pet_id, uhd_dir, tier="uhd")
    assert meta["tier"] == "uhd" and meta["fps"] == 24
    assert (tmp_path / "artifacts" / "uhd-packs" / meta["filename"]).is_file()

    monkeypatch.setattr(build_pet_store_packs, "PACKAGE", tmp_path / "package")
    monkeypatch.setattr(build_pet_store_packs, "SOURCE_PETS", pkg_pets)
    store_out = tmp_path / "store-out"
    catalog = build_pet_store_packs.build_catalog(
        [pet_id], output=store_out, uhd_artifacts=tmp_path / "artifacts" / "uhd-packs"
    )
    [entry] = catalog["pets"]
    assert set(entry["variants"]) == {"standard", "uhd"}
    assert entry["variants"]["uhd"]["fps"] == 24
    assert (store_out / entry["variants"]["uhd"]["filename"]).is_file()
    assert std_dir.is_dir()

def test_real_uhd_row_strips_pack_qa_and_runtime(qapp, tmp_path):
    from PIL import Image
    from tools.pet_pipeline.align import AlignedAction, StabilizationMetrics
    from tools.pet_pipeline.pack_and_qa import pack_and_verify
    from tools.pet_pipeline.spec import AtlasConfig

    actions = (
        ActionSpec("idle", "Idle", "idle", frame_count=384, frame_ms=17, loop=True),
        ActionSpec("moveRight", "Right", "move", direction="right", frame_count=1),
        ActionSpec("moveLeft", "Left", "move", direction="left", mirror_of="moveRight"),
        ActionSpec("wave", "Wave", "interaction", copy_from="moveRight"),
    )
    spec = PetSpec("stripPet", "UHD", "", tmp_path, tmp_path / "out", tmp_path / "cache", None,
                   actions=actions, atlas=AtlasConfig(cell_width=592, cell_height=764,
                   columns_per_row=16, max_rows_per_atlas=24, row_strips=True, pixel_ratio=2))
    with Image.new("RGBA", (592, 764)) as image:
        image.paste((80, 140, 220, 255), (100, 50, 490, 720))
        metrics = StabilizationMetrics(0, 0, 0, 0)
        aligned = {a.name: AlignedAction((image,) * (384 if a.name == "idle" else 1), (), metrics, False)
                   for a in actions}
        report = pack_and_verify(spec, aligned, skip_previews=True)
    assert report["all_gates_pass"] and report["schema_ok"] and report["qt_webp"]["checked"]
    assert report["atlases"]["main"]["size"] == [9472, 18336]
    definition = PetRegistry._load_definition(spec.output_dir / spec.pet_id, is_bundled=False)
    assert len(definition.atlases[0].row_strips) == 24
    catalog = AnimationCatalog.load_definition(definition)
    last = catalog.rendered_frame("idle", 383)
    assert last.cacheable and catalog.rendered_frame("idle", 383) is last
    assert last.image.format() == QImage.Format.Format_ARGB32_Premultiplied
    assert last.body_image.pixelColor(120, 60).alpha() == 255
    assert catalog._atlas_cache.is_cell_resident("main", 23)

def test_colab_tier_pool_preserves_raw_anchors_and_rescales_events():
    from tools.colab_vfi60_build import _plan_action_tiers, _build_master_frame_pool
    action = {"frame_count": 6, "frame_ms": 100, "sample_frames": [0, 2, 6, 10, 15, 20],
              "travel_start_frame": 1, "travel_end_frame": 4}
    plans = _plan_action_tiers("songyu", action, 24, ["standard", "hd", "uhd"])
    positions, indices = _build_master_frame_pool(plans)
    for tier, plan in plans.items():
        assert [positions[index] for index in indices[tier]] == plan["positions"]
        assert plan["positions"][plan["travel_start_frame"]] == 2
        assert plan["positions"][plan["travel_end_frame"]] == 15
    assert all(position.is_integer() for position in plans["hd"]["positions"])
    assert plans["uhd"]["frame_durations"] == [17, 17, 16] * 12
    burst = {"frame_count": 3, "frame_durations": [17, 40, 17], "travel_start_frame": 1, "travel_end_frame": 2}
    plan = _plan_action_tiers("songyu", burst, 3, ["uhd"])["uhd"]
    assert plan["positions"] == [0, 1, 1.5, 2] and plan["travel_end_frame"] == 3


@pytest.mark.parametrize("gate", ["manifest_ok", "schema_ok", "qt_webp", "all_gates_pass"])
def test_tier_builder_rejects_failed_gates(gate):
    report = {"schema_ok": True, "manifest_ok": True, "qt_webp": {"checked": True, "ok": True},
              "all_gates_pass": True}
    report[gate] = {} if gate == "qt_webp" else False
    with pytest.raises(ValueError, match="QA"):
        build_hd_packs._require_pack_qa(report)


def test_colab_yuanyao_stitched_reveal_preserves_both_endpoints_and_duration():
    from tools import colab_vfi60_build as colab

    action = {"frame_count": 234, "frame_durations": [42, 41, 42] * 78, "loop_close": False}
    counts = {"standard": 108, "hd": 234, "uhd": 585}
    plans = colab._plan_action_tiers("yuanyao", action, 234, list(counts))
    for tier, count in counts.items():
        plan = plans[tier]
        assert plan["frame_count"] == count
        assert sum(plan["frame_durations"] or [plan["frame_ms"]] * count) == 9750
        assert (plan["positions"][0], plan["positions"][-1]) == (0, 233)


@pytest.mark.parametrize("pet_id", ["yuanyao", "nangongwan3d", "mazhimo", "songyu", "ziling"])
def test_colab_phase1_versions_only_opted_in_plans(tmp_path, pet_id):
    from tools import colab_vfi60_build as colab

    source = tmp_path / "source.mp4"
    source.write_bytes(b"fixture")
    act = ActionSpec("idle", "Idle", "idle", video=source)
    raw = {"actions": {"idle": {"frame_count": 24}}}
    tiers = ["standard", "hd", "uhd"]
    profiles = {
        tier: {k: colab.TIER_PROFILES[tier][pet_id][k] for k in ("target_frame_ms", "fps", "max_frames_per_action")}
        for tier in tiers
    }
    info = source.stat()
    legacy = ["phase1-v4", str(source), info.st_size, info.st_mtime_ns, raw["actions"]["idle"],
              None, profiles, 2048, 0.5, 2000, colab._REALESRGAN_SHA256]
    key = colab._phase1_source_key(act, raw, pet_id, tiers, 2048, 0.5, 2000)
    expected = legacy + ["vfi-planner-v2"] if pet_id == "yuanyao" else legacy
    assert key == colab._fingerprint(expected)


@pytest.mark.parametrize(("case", "error"), [
    ("omitted", None), ("valid", None), ("missing", "voice.json"), ("missing_manifest", "voice.json"),
    ("malformed", "invalid voice.json"),
    ("empty", "voice.json.clips"), ("unknown", "clip.actions"), ("missing_wav", "voice_second.wav"),
    ("bad_header", "RIFF/WAVE"),
])
def test_colab_explicit_voice_preflight_precedes_gpu_and_output(tmp_path, monkeypatch, capsys, case, error):
    from unittest.mock import Mock
    from test_voice_system import _clip, _write_voice, _write_wav
    from tools import colab_vfi60_build as colab

    spec = tmp_path / "pet.yaml"
    spec.write_text(json.dumps({
        "id": "yuanyao", "display_name": "Yuanyao",
        "actions": {"speak": {"role": "interaction", "label": "Speak", "video": "speak.mp4"}},
    }), encoding="utf-8")
    voice = tmp_path / "voice"
    work, out = tmp_path / "work", tmp_path / "out"
    argv = ["build", "--pet-id", "yuanyao", "--spec", str(spec), "--gpu-only",
            "--work-root", str(work), "--out-zip-dir", str(out)]
    if case != "omitted":
        argv.extend(["--voice-dir", str(voice)])
    if case not in {"omitted", "missing"}:
        voice.mkdir()
    if case == "malformed":
        (voice / "voice.json").write_text("{", encoding="utf-8")
    elif case not in {"omitted", "missing", "missing_manifest"}:
        clips = [_clip(actions=["unknown" if case == "unknown" else "speak"]), _clip("second")]
        _write_voice(voice, [] if case == "empty" else clips, speakingActions={"forms": {"default": "speak"}})
        _write_wav(voice / "voice_first.wav")
        if case == "bad_header":
            (voice / "voice_second.wav").write_bytes(b"invalid")
        elif case != "missing_wav":
            _write_wav(voice / "voice_second.wav")
    monkeypatch.setattr(sys, "argv", argv)
    gpu = Mock(return_value={})
    monkeypatch.setattr(colab, "_run_phase05_super_res", gpu)
    monkeypatch.setattr(colab, "_run_phase1_vfi", Mock(return_value={}))
    monkeypatch.setattr(colab, "_run_phase2_birefnet", Mock(return_value=({}, None)))
    if error:
        with pytest.raises(SystemExit) as exc:
            colab.main()
        assert exc.value.code == 2
        message = capsys.readouterr().err
        assert "--voice-dir" in message and error in message
        gpu.assert_not_called()
        assert not work.exists() and not out.exists()
    else:
        assert colab.main() == 0
        gpu.assert_called_once()


def test_colab_vfi_cache_requires_matching_tiers(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from tools import colab_vfi60_build as colab

    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=SimpleNamespace(empty_cache=lambda: None)))
    source = tmp_path / "source.mp4"
    source.write_bytes(b"fixture")
    action = ActionSpec("idle", "Idle", "idle", video=source, frame_count=2, frame_ms=42)
    spec = SimpleNamespace(actions=[action])
    raw = {"actions": {"idle": {"frame_count": 2, "frame_ms": 42}}}
    extractions = []

    def extract(video, directory, **kwargs):
        directory.mkdir(parents=True)
        files = [directory / f"{index}.png" for index in range(3)]
        for file in files:
            file.write_bytes(file.name.encode())
        extractions.append(video)
        return files

    monkeypatch.setattr(colab, "_extract_raw_24fps", extract)
    for tiers in (["hd"], ["hd"], ["standard", "hd"]):
        plan = colab._run_phase1_vfi("songyu", spec, raw, tiers, tmp_path, tmp_path,
                                    max_height=24, vfi_ds=0.5)
        assert set(plan["idle"]["tiers"]) == set(tiers)
    assert extractions == [source, source]


def test_colab_standard_profile_downsamples_hd_spec(tmp_path):
    from tools import colab_vfi60_build as colab

    profile = build_hd_packs.STANDARD_PROFILES["songyu"]
    hd = build_hd_packs.HD_PROFILES["songyu"]
    action = {
        "label": "Idle", "role": "idle", "video": "idle.mp4",
        "frame_count": 24, "frame_ms": 42, "sample_frames": list(range(24)),
        "travel_start_frame": 5, "travel_end_frame": 19,
    }
    raw = {
        "id": "songyu", "display_name": "Songyu", "actions": {"idle": action},
        "atlas": {key: hd[key] for key in ("pixel_ratio", "cell_width", "cell_height", "row_strips", "webp_quality")},
    }

    tiers = colab._plan_action_tiers("songyu", action, 24, ["standard", "hd"], swap_frame=8)
    plan = tiers["standard"]
    spec = colab._build_tier_spec(
        "songyu", "standard", tmp_path / "pet.yaml", raw, {"idle": {"tiers": tiers}}, tmp_path / "out"
    )

    assert spec.atlas.pixel_ratio == profile["pixel_ratio"] == 1.0
    assert spec.atlas.row_strips is profile["row_strips"] is False
    for field in ("cell_width", "cell_height", "columns_per_row", "max_rows_per_atlas", "webp_quality"):
        assert getattr(spec.atlas, field) == profile[field]
    idle = spec.actions[0]
    assert idle.frame_count == round(24 * 42 / profile["target_frame_ms"]) < tiers["hd"]["frame_count"]
    assert sum(idle.frame_durations) == 24 * 42
    assert round(idle.frame_count * 1000 / sum(idle.frame_durations)) == profile["fps"]
    assert plan["positions"][idle.travel_start_frame] == 5
    assert plan["positions"][idle.travel_end_frame] == 19
    assert plan["positions"][plan["boundaries"][8]] == 8

    burst = colab._plan_action_tiers(
        "songyu", {"role": "burstMove", "frame_count": 4, "frame_ms": 42}, 4, ["standard"]
    )["standard"]
    assert burst["frame_count"] == 3
    assert burst["positions"][0] == 0 and burst["positions"][-1] == 3


def test_colab_cleanup_resumes_only_from_current_phase_fingerprints(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from tools import colab_vfi60_build as colab
    from tools.pet_pipeline.spec import MattingConfig

    cuda = SimpleNamespace(is_available=lambda: False, empty_cache=lambda: None)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=cuda))
    monkeypatch.setitem(sys.modules, "transformers", SimpleNamespace(AutoModelForImageSegmentation=None))
    monkeypatch.setattr(colab, "probe_video", lambda _: {"width": 32, "height": 24})
    monkeypatch.setattr(colab, "_load_realesrgan_x2plus", lambda _: object())
    monkeypatch.setattr(colab, "_upscale_batch_realesrgan", lambda _, frames, **kw: frames)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"fixture")
    action = ActionSpec("idle", "Idle", "idle", video=source, frame_count=4, frame_ms=42,
                        overlay_alpha_mode="additive_black")
    spec = SimpleNamespace(actions=[action], matting=MattingConfig(), reference_image=None)
    raw = {"actions": {"idle": {"frame_count": 4, "frame_ms": 42, "overlay_alpha_mode": "additive_black"}}}
    extractions = []

    def extract(video, directory, **options):
        directory.mkdir(parents=True)
        extractions.append((video, options["max_height"]))
        files = [directory / f"raw_{index:05d}.png" for index in range(1, 5)]
        for file in files:
            colab.Image.new("RGB", (4, 4), "red").save(file)
        return files

    monkeypatch.setattr(colab, "_extract_raw_24fps", extract)

    def build(vfi_ds=0.5):
        sr_dirs = colab._run_phase05_super_res(
            "songyu", spec, raw, ["hd"], tmp_path, max_height=48, sr_min_height=30,
            sr_weights_path=tmp_path / "weights.pth", vfi_ds=vfi_ds,
        )
        plan = colab._run_phase1_vfi(
            "songyu", spec, raw, ["hd"], tmp_path, tmp_path, max_height=48, sr_min_height=30,
            sr_dirs=sr_dirs, vfi_ds=vfi_ds, cleanup_intermediates=True,
        )
        colab._run_phase2_birefnet(spec, plan, tmp_path, cleanup_intermediates=True)
        assert not sr_dirs["idle"].exists()
        assert not (tmp_path / "vfi_rgb" / "idle").exists()

    def pack_only(vfi_ds=0.5):
        return colab._load_pack_only_cache(
            "songyu", spec, raw, ["hd"], tmp_path, max_height=48, sr_min_height=30,
            vfi_ds=vfi_ds, birefnet_batch=0,
        )

    build()
    build()
    assert extractions == [(source, 0)]
    assert len(pack_only()[1]["idle"]) == 4

    with pytest.raises(RuntimeError, match=r"stale action plan for idle.*--gpu-only"):
        pack_only(vfi_ds=0.75)
    build(vfi_ds=0.75)
    assert extractions == [(source, 0)] * 2

    spec.matting = MattingConfig(corner_zero_px=7)
    with pytest.raises(RuntimeError, match=r"stale matted frames for idle.*--gpu-only"):
        pack_only(vfi_ds=0.75)
    build(vfi_ds=0.75)
    assert extractions == [(source, 0)] * 3

    (tmp_path / "matted" / "idle" / "m_0000.png").unlink()
    with pytest.raises(RuntimeError, match=r"missing or stale matted frames for idle.*--gpu-only"):
        pack_only(vfi_ds=0.75)
    build(vfi_ds=0.75)
    assert extractions == [(source, 0)] * 4


def test_colab_realesrgan_rejects_same_size_unpinned_weights_before_load(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from tools import colab_vfi60_build as colab

    weights = tmp_path / "RealESRGAN_x2plus.pth"
    weights.write_bytes(b"invalid")
    monkeypatch.setattr(colab, "_REALESRGAN_SIZE", weights.stat().st_size)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(load=lambda *a, **kw: pytest.fail("unverified torch.load")))
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        colab._load_realesrgan_x2plus(weights)


def test_uhd_strip_lookahead_ignores_played_frames_and_supports_cap_to_native_and_canonical_mirror(
    qapp, qtbot, tmp_path: Path
):
    from shiyi_desktop_pet.async_preloader import AsyncAtlasPreloader, surface_sizes, window_mask_image
    from shiyi_desktop_pet.models import (
        ActionRole, AnimationSpec, PetActionDefinition, PetActionLayerDefinition,
        PetAtlasDefinition, PetDefinition, PetFormDefinition,
    )

    strips = []
    for r in range(3):
        p = tmp_path / f"s{r}.webp"
        img = QImage(32, 8, QImage.Format.Format_RGBA8888)
        img.fill(QColor(0, 0, 0, 0))
        # Asymmetric left-only ink so mirror mask flip is observable.
        for c in range(4):
            img.setPixelColor(c * 8 + 1, 4, QColor(40 + r * 40, 120, 220, 255))
        assert img.save(str(p), "WEBP", 100)
        strips.append(p)

    atlas = PetAtlasDefinition("main", strips[0], 8, 8, tuple(strips))
    spec = AnimationSpec(row=0, frame_count=12, frame_ms=16, loops=None)
    layer = PetActionLayerDefinition("main", 0, 0, 4, 8, hit_test=True)
    idle = PetActionDefinition("idle", "idle", "Idle", 10, spec, ActionRole.IDLE, layers=(layer,))
    move_r = PetActionDefinition("moveRight", "moveRight", "R", 10, spec, ActionRole.MOVE, direction=1, layers=(layer,))
    move_l = PetActionDefinition(
        "moveLeft", "moveLeft", "L", 10, spec, ActionRole.MOVE, direction=-1, mirror_of="moveRight", layers=(layer,)
    )
    form = PetFormDefinition("default", "Default", "idle", "moveRight", "moveLeft", None, "idle", ())
    defn = PetDefinition(
        "uhdOpt", "UHDOpt", "", tmp_path / "pet.json", False, (0, 0),
        (idle, move_r, move_l), (atlas,), (form,), "default", pixel_ratio=2.0,
    )
    catalog = AnimationCatalog.load_definition(defn)
    catalog._atlas_cache.clear()

    # 1) Unplayed-only check: frame 0 & 1 already played (evicted), frames 2 & 3 cached -> row 0 NOT re-queued!
    cached_ids = {
        catalog.strip_surface_key("idle", 2, "full"),
        catalog.strip_surface_key("idle", 3, "full"),
    }
    plans = catalog.upcoming_strip_batch_plans(
        "idle", 2, 100, 1.0, "full",
        loop=False,
        is_cached=lambda ident: ident in cached_ids,
        available_stream_bytes=4096,
        use_canonical_key=True,
    )
    assert all(row != 0 for _, row, _ in plans)
    assert plans[0][:2] == ("main", 1)

    # 2) cap_to_native caps physical size to native cell dims (8x8) even at 300%@2.0x (24x24).
    native = catalog.rendered_frame("idle", 0)
    assert surface_sizes(native, 300, 2.0, cap_to_native=False) == (12, 12, 24, 24)
    assert surface_sizes(native, 300, 2.0, cap_to_native=True) == (12, 12, 8, 8)

    # 3) Canonical mirror sharing + request_opening_strip_batch pins 0 strips in _AtlasCache.
    catalog._atlas_cache.clear()
    preloader = AsyncAtlasPreloader(prepare_window_mask=True, strip_workers=2)
    opened = []
    preloader.preloadFinished.connect(lambda g, p, e: opened.append((g, p, e)))
    try:
        key_r0 = catalog.strip_surface_key("moveRight", 0, "full")
        key_l0 = catalog.strip_surface_key("moveLeft", 0, "full")
        assert key_r0 == key_l0
        preloader.request_opening_strip_batch(
            ("open", 0),
            lambda ic, on_frm: catalog.decode_strip_batch(
                "moveRight", "main", 0, 200, 1.0, "full",
                is_current=ic, start_col=0, on_frame=on_frm, use_canonical_mirror=True,
            ),
            "moveRight-open",
            200,
            1.0,
            frame_identities=catalog.row_frame_identities("moveRight", "main", 0, "full", canonical=True),
        )
        qtbot.waitUntil(lambda: len(opened) == 1)
        assert opened[0][1] == "moveRight-open" and opened[0][2] is None
        qtbot.waitUntil(lambda: preloader.is_frame_cached(catalog.strip_surface_key("moveRight", 3, "full"), 200, 1.0))
        # Zero strips pinned in _AtlasCache!
        assert not catalog._atlas_cache._images
        # moveLeft reuses moveRight's cached unmirrored surface and flips its mask.
        _, surface, _ = preloader.ready_frame(key_l0, 200, 1.0)
        mirrored_frame = catalog.make_strip_rendered_frame("moveLeft", 0, "full", surface)
        assert mirrored_frame.mirrored is True
        mask_r = window_mask_image(catalog.make_strip_rendered_frame("moveRight", 0, "full", surface), surface, 200, 1.0)
        mask_l = window_mask_image(mirrored_frame, surface, 200, 1.0)
        assert mask_l == mask_r.flipped(Qt.Orientation.Horizontal)

        # Decoding moveLeft FIRST with prepare_window_mask=True must cache an UNMIRRORED canonical mask,
        # so moveRight gets the unmirrored mask and moveLeft flips it once (never double-flipped).
        preloader.surface_cache.clear()
        preloader.request_strip_batch(
            ("left-first", 0),
            lambda ic, on_frm: catalog.decode_strip_batch(
                "moveLeft", "main", 0, 200, 1.0, "full",
                is_current=ic, start_col=0, on_frame=on_frm, use_canonical_mirror=True,
            ),
            200,
            1.0,
            frame_identities=catalog.row_frame_identities("moveLeft", "main", 0, "full", canonical=True),
            stream_publish=True,
        )
        qtbot.waitUntil(lambda: preloader.is_frame_cached(key_l0, 200, 1.0))
        cached_frame, cached_surf, cached_mask = preloader.ready_frame(key_l0, 200, 1.0)
        assert cached_frame.mirrored is False
        assert cached_mask is not None and cached_mask == mask_r
        left_mask = cached_mask.flipped(Qt.Orientation.Horizontal)
        assert left_mask == mask_l and left_mask != mask_r
    finally:
        preloader.shutdown()


def test_idle_warmup_and_all_52_mirrored_burst_frames_use_distinct_physical_cells(qapp, tmp_path):
    from dataclasses import replace

    from shiyi_desktop_pet.async_preloader import SurfaceCache
    from shiyi_desktop_pet.models import (
        ActionRole, AnimationSpec, PetActionDefinition, PetActionLayerDefinition,
        PetAtlasDefinition, PetDefinition, PetFormDefinition,
    )

    strips = []
    for row in range(8):
        path = tmp_path / f"row{row}.webp"
        image = QImage(64, 8, QImage.Format.Format_RGBA8888)
        image.fill(Qt.GlobalColor.transparent)
        for col in range(8):
            color = QColor(32 + row * 25, 24 + col * 28, 180, 255)
            for x in (1, 2, 3):
                for y in range(2, 6):
                    image.setPixelColor(col * 8 + x, y, color)
        assert image.save(str(path), "WEBP", 100)
        strips.append(path)

    atlas = PetAtlasDefinition("main", strips[0], 8, 8, tuple(strips))
    idle = PetActionDefinition(
        "idle", "idle", "Idle", 0, AnimationSpec(0, 8, 18, None), ActionRole.IDLE,
        layers=(PetActionLayerDefinition("main", 0, 0, 4, 8, hit_test=True),),
    )
    burst_right = PetActionDefinition(
        "burstRight", "burstRight", "Burst right", 0, AnimationSpec(1, 52, 18, 1),
        ActionRole.BURST_MOVE, direction=1,
        layers=(PetActionLayerDefinition("main", 1, 2, 3, 8, hit_test=True),),
    )
    burst_left = replace(
        burst_right, key="burstLeft", action_id="burstLeft", label="Burst left",
        direction=-1, mirror_of="burstRight",
    )
    move = replace(
        burst_right, key="moveRight", action_id="moveRight", label="Move right",
        role=ActionRole.MOVE, pixel_ratio=1.0,
    )
    lead_in = replace(
        idle, key="leadIn", action_id="leadIn", label="Lead in", role=ActionRole.INTERACTION,
        spec=AnimationSpec(1, 2, 18, 1),
        layers=(PetActionLayerDefinition("main", 1, 0, 4, 8, hit_test=True),),
    )
    form = PetFormDefinition(
        "default", "Default", "idle", "moveRight", None, None, "idle", ("leadIn",),
        burst_right_action="burstRight", burst_left_action="burstLeft",
    )
    catalog = AnimationCatalog.load_definition(PetDefinition(
        "physical", "Physical", "", tmp_path / "pet.json", False, (0, 0),
        (idle, burst_right, burst_left, move, lead_in), (atlas,), (form,), "default", pixel_ratio=2.0,
    ))
    cache = SurfaceCache(max_bytes=25 * 1024)
    tag = ("default", "full")

    def warm_row(action, row, *, resident):
        results = catalog.decode_strip_batch(action, "main", row, 200, 1.0, use_canonical_mirror=True)
        assert tuple(key for key, _, _ in results) == catalog.row_frame_identities(
            action, "main", row, canonical=True
        )
        for key, frame, surface in results:
            assert cache.put(
                key, 200, 1.0, surface, frame=frame, resident=resident,
                priority=catalog.resident_priority(action), tag=tag,
            )
        return {key for key, _, _ in results}

    for action in ("idle", "burstLeft", "burstRight"):
        assert catalog.prefers_resident_surfaces(action, 200, 1.0, budget_bytes=cache.resident_budget_bytes)
    assert catalog.resident_priority("idle") == 2
    assert catalog.resident_priority("burstLeft") == 1
    assert not catalog.prefers_resident_surfaces(
        "moveRight", 200, 1.0, budget_bytes=cache.resident_budget_bytes
    )

    idle_keys = warm_row("idle", 0, resident=True)
    lead_keys = warm_row("leadIn", 1, resident=False)
    plans = catalog.upcoming_strip_batch_plans(
        "burstLeft", 0, 200, 1.0, use_canonical_key=True,
        is_cached=lambda key: cache.contains_ready(key, 200, 1.0),
    )
    assert plans[0] == ("main", 1, 2)
    burst_keys = set().union(*(warm_row("burstLeft", row, resident=True) for row in range(1, 8)))
    assert len(idle_keys | lead_keys | burst_keys) == 62

    warm_row("moveRight", 1, resident=False)
    warm_row("moveRight", 2, resident=False)
    assert cache.resident_bytes == 60 * 8 * 8 * 4
    assert all(cache.contains_ready(key, 200, 1.0) for key in idle_keys)
    for index in range(52):
        row, col = divmod(2 + index, 8)
        key = catalog.strip_surface_key("burstLeft", index)
        assert key == ("physical", "cell", "main", row + 1, col, 2000)
        assert key == catalog.strip_surface_key("burstRight", index)
        surface = cache.get(key, 200, 1.0)
        assert surface is not None
        compact = catalog.make_strip_rendered_frame("burstLeft", index, "full", surface)
        rehydrated = catalog.rehydrate_strip_frame(compact)
        assert rehydrated is not None and rehydrated.mirrored
        assert rehydrated.image == surface == catalog.rendered_frame("burstRight", index).image
        assert surface.flipped(Qt.Orientation.Horizontal) == catalog.rendered_frame("burstLeft", index).image


def test_display_scale_form_transition_strip_batch_straddling_swap_frame(qapp, tmp_path: Path):
    from shiyi_desktop_pet.models import (
        ActionRole, AnimationSpec, PetActionDefinition, PetActionLayerDefinition,
        PetAtlasDefinition, PetDefinition, PetFormDefinition, PetFormTransitionEffect,
    )

    p_idle_a = tmp_path / "idle_a.webp"
    p_idle_b = tmp_path / "idle_b.webp"
    p_fx = tmp_path / "fx.webp"
    for path, color in (
        (p_idle_a, QColor(200, 20, 20, 255)),
        (p_idle_b, QColor(20, 20, 200, 255)),
        (p_fx, QColor(20, 200, 20, 128)),
    ):
        img = QImage(32, 8, QImage.Format.Format_RGBA8888)
        img.fill(color)
        img.setPixelColor(0, 0, QColor(0, 0, 0, 0))
        assert img.save(str(path), "WEBP", 100)

    atlases = (
        PetAtlasDefinition("a", p_idle_a, 8, 8, (p_idle_a,)),
        PetAtlasDefinition("b", p_idle_b, 8, 8, (p_idle_b,)),
        PetAtlasDefinition("fx", p_fx, 8, 8, (p_fx,)),
    )
    spec = AnimationSpec(row=0, frame_count=4, frame_ms=16, loops=1)
    actions = (
        PetActionDefinition("idleA", "idleA", "A", 10, spec, ActionRole.IDLE,
                            layers=(PetActionLayerDefinition("a", 0, 0, 4, 8, hit_test=True),)),
        PetActionDefinition("idleB", "idleB", "B", 10, spec, ActionRole.IDLE,
                            layers=(PetActionLayerDefinition("b", 0, 0, 4, 8, hit_test=True),)),
        PetActionDefinition("shift", "shift", "Shift", 0, spec, ActionRole.INTERACTION,
                            layers=(PetActionLayerDefinition("fx", 0, 0, 4, 8, hit_test=True),)),
    )
    forms = (
        PetFormDefinition("formA", "A", "idleA", None, None, None, "idleA", ()),
        PetFormDefinition("formB", "B", "idleB", None, None, None, "idleB", ()),
    )
    defn = PetDefinition(
        "transPet", "Trans", "", tmp_path / "pet.json", False, (0, 0),
        actions, atlases, forms, "formA",
        form_transition_effect=PetFormTransitionEffect("shift", swap_frame=2),
        pixel_ratio=2.0,
    )
    catalog = AnimationCatalog.load_definition(defn)
    catalog._atlas_cache.clear()
    assert catalog.can_batch_transition("full")

    published = []
    catalog.decode_transition_strip_batch(
        "formA", "formB", "fx", 0, 100, 1.0, "full",
        on_frame=lambda ident, frame, surf: (published.append((ident, frame, surf)), True)[1],
    )
    assert len(published) == 4
    # Zero strips pinned in _AtlasCache!
    assert not catalog._atlas_cache._images
    # Before swap_frame (0, 1) -> red idleA under green fx; at/after swap_frame (2, 3) -> blue idleB under green fx.
    c_before = published[0][2].pixelColor(2, 2)
    c_after = published[2][2].pixelColor(2, 2)
    assert c_before.red() > c_before.blue()
    assert c_after.blue() > c_after.red()


def test_uhd_hard_row_horizon_prevents_wrap_eviction_and_preview_uses_overlay(qapp, tmp_path: Path):
    from app_support import _controller
    from shiyi_desktop_pet.menu_controller import MenuCommand
    from shiyi_desktop_pet.models import (
        ActionRole, AnimationSpec, PetActionDefinition, PetActionLayerDefinition,
        PetAtlasDefinition, PetDefinition, PetFormDefinition, PetFormTransitionEffect,
    )
    from shiyi_desktop_pet.settings import AppSettings

    strips = []
    for r in range(8):
        p = tmp_path / f"h{r}.webp"
        img = QImage(32, 8, QImage.Format.Format_RGBA8888)
        img.fill(QColor(20 + r * 20, 100, 180, 255))
        img.setPixelColor(0, 0, QColor(0, 0, 0, 0))
        assert img.save(str(p), "WEBP", 100)
        strips.append(p)

    atlas = PetAtlasDefinition("main", strips[0], 8, 8, tuple(strips))
    idle_spec = AnimationSpec(row=0, frame_count=32, frame_ms=16, loops=None)
    fx_spec = AnimationSpec(row=0, frame_count=4, frame_ms=16, loops=1)
    idle = PetActionDefinition(
        "idle", "idle", "Idle", 10, idle_spec, ActionRole.IDLE,
        layers=(PetActionLayerDefinition("main", 0, 0, 4, 8, hit_test=True),),
    )
    shift = PetActionDefinition(
        "shift", "shift", "Shift", 0, fx_spec, ActionRole.INTERACTION,
        layers=(PetActionLayerDefinition("main", 0, 0, 4, 8, hit_test=True),),
    )
    form_a = PetFormDefinition("formA", "A", "idle", None, None, None, "idle", ())
    form_b = PetFormDefinition("formB", "B", "idle", None, None, None, "idle", ())
    defn = PetDefinition(
        "horizonPet", "Horizon", "", tmp_path / "pet.json", False, (0, 0),
        (idle, shift), (atlas,), (form_a, form_b), "formA",
        form_transition_effect=PetFormTransitionEffect("shift", swap_frame=2),
        pixel_ratio=2.0,
    )
    catalog = AnimationCatalog.load_definition(defn)
    strip_bytes = catalog.strip_surface_bytes("idle", 100, 1.0, "full")

    # Budget fits 3 strips -> horizon_strips = max(1, min(6, 3 - 1)) = 2 total rows (cached + uncached).
    cached_rows_0_1 = {
        catalog.strip_surface_key("idle", f, "full") for f in range(8)
    }
    horizon: list[tuple[str, int]] = []
    plans = catalog.upcoming_strip_batch_plans(
        "idle", 0, 100, 1.0, "full",
        loop=True,
        is_cached=lambda ident: ident in cached_rows_0_1,
        available_stream_bytes=strip_bytes * 3,
        use_canonical_key=True,
        horizon_out=horizon,
    )
    # Rows 0 and 1 already fill the 2-row horizon -> must NOT scan into rows 2..7!
    assert horizon == [("main", 0), ("main", 1)]
    assert plans == ()

    # A warm probe uses the unplayed cells only, and still reports both rows
    # so the preloader can prune jobs outside this horizon.
    horizon.clear()
    probes = []

    def all_ready(keys):
        probes.append(keys)
        return all(key in cached_rows_0_1 for key in keys)

    assert catalog.upcoming_strip_batch_plans(
        "idle", 2, 100, 1.0, loop=True, use_canonical_key=True, horizon_out=horizon,
        available_stream_bytes=strip_bytes * 3, are_cached=all_ready,
        is_cached=lambda key: pytest.fail(f"Redundant single-cell probe for {key}"),
    ) == ()
    assert horizon == [("main", 0), ("main", 1)]
    assert probes == [tuple(catalog.strip_surface_key("idle", f, "full") for f in range(2, 8))]

    # An incomplete group must consult individual terminal states before
    # choosing the first column to refill, including across a loop boundary.
    ready_or_terminal = {catalog.strip_surface_key("idle", f, "full") for f in (30, 31, 0, 1)}
    assert catalog.upcoming_strip_batch_plans(
        "idle", 30, 100, 1.0, loop=True, use_canonical_key=True,
        available_stream_bytes=strip_bytes * 3, are_cached=all_ready,
        is_cached=ready_or_terminal.__contains__,
    ) == (("main", 0, 2),)
    assert probes[-1] == tuple(catalog.strip_surface_key("idle", f, "full") for f in (30, 31, 0, 1, 2, 3))

    # Advance playhead to row 2 -> horizon covers rows 2 and 3 only.
    horizon.clear()
    plans = catalog.upcoming_strip_batch_plans(
        "idle", 8, 100, 1.0, "full",
        loop=True,
        is_cached=lambda ident: ident in cached_rows_0_1,
        available_stream_bytes=strip_bytes * 3,
        use_canonical_key=True,
        horizon_out=horizon,
    )
    assert horizon == [("main", 2), ("main", 3)]
    assert [(aid, row) for aid, row, _ in plans] == [("main", 2), ("main", 3)]

    # The opening can use its second row when the stream budget fits exactly two rows.
    plans = catalog.upcoming_strip_batch_plans(
        "idle", 0, 100, 1.0, available_stream_bytes=strip_bytes * 2, use_canonical_key=True,
    )
    assert plans == (("main", 0, 0), ("main", 1, 0))

    # Budget fits >=5 strips -> horizon_strips = min(6, fit) (5 strips instead of 4 for wide 300%),
    # and in-flight strips inside the horizon must NOT starve the frontier row via double-counting.
    horizon.clear()
    plans = catalog.upcoming_strip_batch_plans(
        "idle", 8, 100, 1.0, "full",
        loop=True,
        is_cached=lambda ident: ident in cached_rows_0_1,
        available_stream_bytes=strip_bytes * 5,
        inflight_bytes=strip_bytes * 4,
        use_canonical_key=True,
        horizon_out=horizon,
    )
    assert len(horizon) == 5 and len(plans) == 5

    # Previewing formTransitionEffect action routes through overlay=(current_form, current_form).
    app, *_ = _controller(
        qapp,
        catalog_factory=lambda *_: catalog,
        settings=AppSettings(sound_enabled=False),
    )
    try:
        app.dispatch_menu(MenuCommand("preview_action", "shift"))
        assert app._active_strip_action == ("shift", ("formA", "formA"))
    finally:
        app.shutdown()
