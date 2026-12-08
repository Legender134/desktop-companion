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


def test_60fps_480_frame_manifest_validates_and_loads_in_registry_and_catalog(
    qapp, repo_root: Path, tmp_path: Path
):
    """60 FPS manifest (frameMs=16, frameCount=480) passes schema, registry, and catalog."""
    pack = tmp_path / "fastPet"
    pack.mkdir()
    # 16 columns x 30 rows of 8x8 cells via 30 rowStrips -> 480 frames
    strip_names = [f"sheet_r{row:02d}.webp" for row in range(30)]
    for idx, name in enumerate(strip_names):
        img = QImage(16 * 8, 8, QImage.Format.Format_RGBA8888)
        img.fill(QColor(30 + (idx * 7) % 200, 140, 220, 255))
        img.setPixelColor(0, 0, QColor(0, 0, 0, 0))
        assert img.save(str(pack / name), "WEBP", 100)

    manifest = {
        "spriteVersionNumber": 4,
        "id": "fastPet",
        "displayName": "极速灵伴",
        "description": "60 FPS 480-frame manifest test",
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
                "frameCount": 480,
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
    schema = json.loads((repo_root / "schemas" / "pet-pack.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(manifest)

    (pack / "pet.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    snapshot = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition).refresh()
    assert snapshot.issues == ()
    definition = snapshot.by_id("fastPet")
    assert definition is not None
    catalog = AnimationCatalog.load_definition(definition)
    spec = catalog.spec("idle")
    assert spec.frame_count == 480
    assert spec.frame_ms == 16
    assert spec.ms_until_next_frame(0) == 16
    assert spec.ms_until_next_frame(15) == 1
    last_frame = catalog.rendered_frame("idle", 479)
    assert last_frame.image.width() == 8 and last_frame.image.height() == 8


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
    assert "超清 60fps" not in capabilities(pet) and "高清 24fps" not in capabilities(pet)

    # HD enabled -> hd
    hd_enabled.add("nangongwan")
    pet = registry.refresh().by_id("nangongwan")
    assert pet.pack_tier == "hd" and pet.is_hd_pack
    assert pet.manifest_path.parent == hd_dir
    assert "高清 24fps" in capabilities(pet)

    # Both HD and UHD enabled -> uhd takes precedence over hd
    uhd_enabled.add("nangongwan")
    pet = registry.refresh().by_id("nangongwan")
    assert pet.pack_tier == "uhd" and pet.is_hd_pack
    assert pet.manifest_path.parent == uhd_dir
    assert "超清 60fps" in capabilities(pet)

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
    assert variant.label == "超清版"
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
    uhd_dir = _write_tier_pack(tmp_path / "uhd_src", pet_id, pixel_ratio=1.5, frame_ms=42)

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
    assert not last.cacheable and last.body_image.pixelColor(120, 60).alpha() == 255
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
