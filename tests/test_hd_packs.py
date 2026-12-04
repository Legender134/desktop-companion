"""End-to-end tests for HiDPI pixelRatio rendering and optional HD resource packs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sys
import threading
import zipfile

import pytest
from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractButton

from app_support import FakeHook, FakeStartup, FakeTray, MemorySettingsStore
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.hd_pack_service import (
    HdPackController,
    HdPackEntry,
    download_and_install_hd_pack,
)
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings, SettingsStore

_SERVER_PARENT = Path(__file__).resolve().parents[1] / "server"
if str(_SERVER_PARENT) not in sys.path:
    sys.path.insert(0, str(_SERVER_PARENT))

from desktop_companion_server.app import ServerConfig, create_server


def _build_hd_shiyi_zip(out_zip: Path, tmp_dir: Path) -> tuple[Path, str, int]:
    """Create a valid 2x HiDPI (pixelRatio=2.0) zip pack from bundled shiyi."""
    src_dir = resource_root() / "pets" / "shiyi"
    stage = tmp_dir / "shiyi_hd_src"
    if stage.exists():
        shutil.rmtree(stage)
    shutil.copytree(src_dir, stage)

    manifest_path = stage / "pet.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["pixelRatio"] = 2.0
    for atlas in manifest["atlases"].values():
        atlas["cellWidth"] *= 2
        atlas["cellHeight"] *= 2
        webp = stage / atlas["path"]
        with Image.open(webp) as img:
            upscaled = img.resize((img.width * 2, img.height * 2), Image.Resampling.NEAREST)
            upscaled.save(webp, format="WEBP", quality=80)
    for action in manifest["actions"].values():
        for layer in action.get("layers", []):
            layer["anchorX"] *= 2
            layer["anchorY"] *= 2
            if "offsetX" in layer:
                layer["offsetX"] *= 2
            if "offsetY" in layer:
                layer["offsetY"] *= 2
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        for file_path in sorted(stage.rglob("*")):
            if file_path.is_file():
                zf.write(file_path, arcname=f"shiyi/{file_path.relative_to(stage).as_posix()}")

    raw = out_zip.read_bytes()
    return out_zip, hashlib.sha256(raw).hexdigest(), len(raw)


@pytest.fixture
def local_hd_backend(tmp_path: Path):
    cfg = ServerConfig(
        host="127.0.0.1",
        port=0,
        data_dir=tmp_path / "server_data",
        admin_password="hd-secret-password",
        session_secret="b" * 64,
    )
    server = create_server(cfg)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", server.app
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_hd_pack_pets_setting_round_trip(tmp_path: Path):
    store = SettingsStore(tmp_path / "settings.ini")
    assert store.load().hd_pack_pets == frozenset()
    store.save(AppSettings(hd_pack_pets=frozenset({"songyu", "ziling", "../invalid"})))
    loaded = store.load()
    assert loaded.hd_pack_pets == frozenset({"songyu", "ziling"})


def test_hd_zip_slip_is_rejected(local_hd_backend, tmp_path: Path):
    base_url, server_app = local_hd_backend
    evil_zip = server_app.hd_packs.hd_dir / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", "bad")
    raw = evil_zip.read_bytes()
    entry = HdPackEntry(
        pet_id="shiyi",
        display_name="十一",
        filename="evil.zip",
        download_url=f"{base_url}/downloads/hd-packs/evil.zip",
        sha256=hashlib.sha256(raw).hexdigest(),
        size_bytes=len(raw),
    )
    with pytest.raises(ValueError, match="非法路径"):
        download_and_install_hd_pack(entry, tmp_path / "hd-packs")
    assert not (tmp_path / "hd-packs" / "shiyi").exists()


def test_hd_pack_download_live_switch_hidpi_and_delete(qapp, qtbot, local_hd_backend, tmp_path: Path):
    base_url, server_app = local_hd_backend
    zip_path, sha_hex, size_bytes = _build_hd_shiyi_zip(tmp_path / "shiyi-hd-v1.0.0.zip", tmp_path)

    # Stage zip into server HD store & test old-version pruning on upsert
    (server_app.hd_packs.hd_dir / "shiyi-hd-v0.9.0.zip").write_bytes(b"old-zip")
    shutil.copy2(zip_path, server_app.hd_packs.hd_dir / "shiyi-hd-v1.0.0.zip")
    server_app.hd_packs.upsert_pack(
        {
            "pet_id": "shiyi",
            "display_name": "十一",
            "version": "1.0.0",
            "fps": 24,
            "resolution": "384×416 (2× HiDPI)",
            "pixel_ratio": 2.0,
            "description": "测试 2× 超清资源包",
            "filename": "shiyi-hd-v1.0.0.zip",
            "sha256": sha_hex,
        },
        base_url,
    )
    # Old zip pruned, only v1.0.0 remains
    assert [f["filename"] for f in server_app.hd_packs.list_files()] == ["shiyi-hd-v1.0.0.zip"]

    hd_root = tmp_path / "appdata" / "hd-packs"
    bundled_copy = tmp_path / "bundled_pets"
    shutil.copytree(resource_root() / "pets" / "shiyi", bundled_copy / "shiyi")

    store = MemorySettingsStore(AppSettings(pet_id="shiyi"))
    hd_controller = HdPackController(server_url=base_url, hd_root=hd_root)
    holder: dict[str, DesktopPetApplication] = {}
    registry = PetRegistry(
        bundled_copy,
        tmp_path / "user_pets",
        validator=AnimationCatalog.load_definition,
        hd_root=hd_root,
        hd_enabled_supplier=lambda: holder["app"].settings.hd_pack_pets if "app" in holder else frozenset(),
    )
    app = DesktopPetApplication(
        qapp,
        settings_store=store,
        startup_manager=FakeStartup(),
        pet_registry=registry,
        hook_factory=FakeHook,
        tray_factory=FakeTray,
        hd_pack_controller=hd_controller,
        server_url=base_url,
        auto_check_updates=False,
    )
    holder["app"] = app

    try:
        # Baseline default pack: 192x208 logical size, pixel_ratio 1.0
        assert app.catalog.is_hd_pack is False
        assert app.catalog.pixel_ratio == 1.0
        default_size = app.catalog.base_body_size(app.catalog.default_form)
        default_window_size = (app.window.width(), app.window.height())

        # Open Updates & Feedback page and fetch HD catalog
        hub = app.ui.open_hub("updates_feedback")
        refresh_btn = hub.page.findChild(QAbstractButton, "refreshHdPacksButton")
        qtbot.mouseClick(refresh_btn, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: len(hd_controller.catalog) == 1, timeout=5000)

        # Download HD pack -> verifies SHA-256, extracts, auto-activates HD mode live!
        dl_btn = hub.page.findChild(QAbstractButton, "hdPackDownload_shiyi")
        assert dl_btn is not None
        qtbot.mouseClick(dl_btn, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: app.catalog.is_hd_pack is True, timeout=10000)

        # Verify 2x HiDPI renders at the EXACT SAME logical size!
        assert app.catalog.pixel_ratio == 2.0
        assert app.catalog.base_body_size(app.catalog.default_form) == default_size
        assert (app.window.width(), app.window.height()) == default_window_size
        assert "shiyi" in app.settings.hd_pack_pets

        # Switch back to Default pack from Gallery page
        hub.show_page("gallery")
        default_pill = hub.page.findChild(QAbstractButton, "gallery_hd_mode_shiyi_default")
        assert default_pill is not None
        qtbot.mouseClick(default_pill, Qt.MouseButton.LeftButton)
        assert app.catalog.is_hd_pack is False
        assert app.catalog.pixel_ratio == 1.0
        assert "shiyi" not in app.settings.hd_pack_pets

        # Switch back to HD pack from Gallery page
        hd_pill = hub.page.findChild(QAbstractButton, "gallery_hd_mode_shiyi_hd")
        assert hd_pill is not None
        qtbot.mouseClick(hd_pill, Qt.MouseButton.LeftButton)
        assert app.catalog.is_hd_pack is True
        assert app.catalog.pixel_ratio == 2.0

        # Delete HD pack -> seamlessly falls back to default and removes directory
        remove_btn = hub.page.findChild(QAbstractButton, "galleryHdRemove_shiyi")
        assert remove_btn is not None
        qtbot.mouseClick(remove_btn, Qt.MouseButton.LeftButton)
        assert app.catalog.is_hd_pack is False
        assert not (hd_root / "shiyi").exists()
        assert "shiyi" not in app.settings.hd_pack_pets
    finally:
        app.shutdown()
        app.window.close()


def test_transition_frame_preserves_hidpi_pixel_ratio(qapp, tmp_path: Path):
    """Form transition overlays must inherit pixel_ratio so logical size stays stable."""
    src_ziling = resource_root() / "pets" / "ziling"
    hd_ziling = tmp_path / "ziling"
    shutil.copytree(src_ziling, hd_ziling)
    manifest_path = hd_ziling / "pet.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["pixelRatio"] = 1.5
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    snap = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition).refresh()
    defn = snap.by_id("ziling")
    assert defn is not None
    catalog = AnimationCatalog.load_definition(defn)
    expected_size = catalog.base_body_size("default")
    tf = catalog.transition_frame("default", "whiteForm", 0)
    assert abs(tf.pixel_ratio - 1.5) < 1e-4
    from PySide6.QtGui import QImage
    from shiyi_desktop_pet.pet_window import PetWindow

    win = PetWindow(catalog, use_window_mask=False)
    try:
        win.set_frame(tf, 100)
        assert (win.width(), win.height()) == expected_size
        assert win.mask().isEmpty()
        assert win._scaled_image.format() == QImage.Format.Format_ARGB32_Premultiplied
    finally:
        win.close()


def test_animation_spec_ms_until_next_frame_exact_24fps_pacing():
    from shiyi_desktop_pet.models import AnimationSpec

    spec = AnimationSpec(row=0, frame_count=73, frame_ms=42, loops=None)
    assert spec.ms_until_next_frame(0) == 42
    assert spec.ms_until_next_frame(10) == 32
    assert spec.ms_until_next_frame(41) == 1
    assert spec.ms_until_next_frame(42) == 42

    var_spec = AnimationSpec(row=0, frame_count=3, frame_ms=40, loops=1, frame_durations=(30, 50, 70))
    assert var_spec.ms_until_next_frame(0) == 30
    assert var_spec.ms_until_next_frame(29) == 1
    assert var_spec.ms_until_next_frame(30) == 50
    assert var_spec.ms_until_next_frame(80) == 70


def test_async_atlas_preloader_runs_off_thread_and_cancels_stale(qapp, qtbot):
    import threading
    from shiyi_desktop_pet.async_preloader import AsyncAtlasPreloader

    preloader = AsyncAtlasPreloader()
    completed: list[tuple[int, object, object]] = []
    worker_threads: list[int] = []
    main_tid = threading.get_ident()
    gate = threading.Event()

    preloader.preloadFinished.connect(lambda gen, payload, err: completed.append((gen, payload, err)))
    try:
        gen1 = preloader.request(lambda: (gate.wait(2.0), worker_threads.append(threading.get_ident())), "stale")
        gen2 = preloader.request(lambda: worker_threads.append(threading.get_ident()), "fresh")
        gate.set()
        qtbot.waitUntil(lambda: len(completed) == 1, timeout=3000)
        assert completed == [(gen2, "fresh", None)]
        assert gen2 > gen1
        assert all(tid != main_tid for tid in worker_threads)
    finally:
        preloader.shutdown()


def test_row_strip_atlas_decodes_only_needed_row_and_reports_lookahead(qapp, tmp_path: Path):
    """Row-sharded HD atlases decode single rows on demand and report upcoming rows."""
    from PySide6.QtGui import QColor, QImage

    pack = tmp_path / "stripPet"
    pack.mkdir()
    # 2 cols x 3 rows of 8x8 cells = 16x8 per strip
    strip_names = ["sheet_r00.webp", "sheet_r01.webp", "sheet_r02.webp"]
    for idx, name in enumerate(strip_names):
        img = QImage(16, 8, QImage.Format.Format_RGBA8888)
        img.fill(QColor(40 + idx * 60, 120, 200, 255))
        img.setPixelColor(15, 0, QColor(0, 0, 0, 0))
        assert img.save(str(pack / name), "WEBP", 100)

    manifest = {
        "spriteVersionNumber": 4,
        "id": "stripPet",
        "displayName": "分片测试",
        "description": "Row strip unit test",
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
                "label": "待机",
                "role": "idle",
                "frameCount": 6,
                "frameMs": 42,
                "loop": True,
                "layers": [{"atlas": "main", "row": 0, "startColumn": 0, "anchorX": 4, "anchorY": 8, "hitTest": True}],
            },
            "moveRight": {
                "label": "右移",
                "role": "move",
                "direction": "right",
                "frameCount": 2,
                "frameMs": 42,
                "loop": True,
                "layers": [{"atlas": "main", "row": 0, "startColumn": 0, "anchorX": 4, "anchorY": 8, "hitTest": True}],
            },
            "moveLeft": {
                "label": "左移",
                "role": "move",
                "direction": "left",
                "mirrorOf": "moveRight",
                "frameCount": 2,
                "frameMs": 42,
                "loop": True,
                "layers": [{"atlas": "main", "row": 0, "startColumn": 0, "anchorX": 4, "anchorY": 8, "hitTest": True}],
            },
            "wave": {
                "label": "招手",
                "role": "interaction",
                "frameCount": 2,
                "frameMs": 42,
                "loop": False,
                "layers": [{"atlas": "main", "row": 0, "startColumn": 0, "anchorX": 4, "anchorY": 8, "hitTest": True}],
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
    (pack / "pet.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    snap = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition).refresh()
    assert snap.issues == ()
    defn = snap.by_id("stripPet")
    assert defn is not None and len(defn.atlases[0].row_strips) == 3

    cat = AnimationCatalog.load_definition(defn)
    # Only row 0 decoded for icon; rows 1 & 2 not decoded yet!
    assert cat._atlas_cache.is_cell_resident("main", 0)
    assert not cat._atlas_cache.is_cell_resident("main", 1)
    assert cat.next_unloaded_row_for_action("idle", 0) == ("main", 1)

    cat.preload_row("main", 1)
    assert cat._atlas_cache.is_cell_resident("main", 1)
    assert cat.next_unloaded_row_for_action("idle", 0) == ("main", 2)

    f_row2 = cat.rendered_frame("idle", 4)
    assert f_row2.image.pixelColor(0, 0).red() == 160
    assert cat._atlas_cache.is_cell_resident("main", 2)
    assert cat.next_unloaded_row_for_action("idle", 4) is None
