"""End-to-end tests for HiDPI pixelRatio rendering and optional HD resource packs."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import shutil
import stat
import sys
import threading
from types import SimpleNamespace
import zipfile

import pytest
from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractButton

from app_support import FakeHook, FakeStartup, FakeTray, MemorySettingsStore
from pack_support import dynamic_manifest, write_fixture_atlases, write_manifest
from shiyi_desktop_pet._pack_archive_io import valid_install_transaction_id
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.hd_pack_service import (
    HdPackController,
    HdPackEntry,
    download_and_install_hd_pack,
    pack_has_update,
    read_installed_pack_sha256,
)
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.pet_store_service import PetStoreController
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


def test_hd_download_rejects_oversize_stream_without_catalog_size(tmp_path, monkeypatch):
    from shiyi_desktop_pet import hd_pack_service as packs

    payload = b"oversized"
    monkeypatch.setattr(packs, "_MAX_EXTRACTED_BYTES", 8)
    monkeypatch.setattr(packs, "_DOWNLOAD_CHUNK_BYTES", 4)
    entry = HdPackEntry(
        "songyu", "宋玉", download_url="http://localhost/songyu-hd.zip",
        sha256=hashlib.sha256(payload).hexdigest(), size_bytes=None,
    )
    root = tmp_path / "hd-packs"
    progress = []
    with pytest.raises(ValueError, match="超过下载大小上限"):
        download_and_install_hd_pack(
            entry, root, opener=lambda *args, **kwargs: io.BytesIO(payload),
            progress_cb=lambda downloaded, total: progress.append((downloaded, total)),
        )
    assert progress == [(4, None), (8, None)]
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("member", [".pack-receipt.json", "songyu/.PACK-RECEIPT.JSON/"])
def test_hd_archive_cannot_supply_install_receipt(member, tmp_path):
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as archive:
        archive.writestr(member, '{"sha256":"' + "f" * 64 + '"}')
    payload = raw.getvalue()
    entry = HdPackEntry(
        "songyu", "宋玉", download_url="http://localhost/songyu-hd.zip",
        sha256=hashlib.sha256(payload).hexdigest(), size_bytes=len(payload),
    )
    root = tmp_path / "hd-packs"
    with pytest.raises(ValueError, match="不能包含安装收据"):
        download_and_install_hd_pack(entry, root, opener=lambda *args, **kwargs: io.BytesIO(payload))
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("payload", [
    b"{",
    b"[]",
    b'{"sha256": 123}',
    json.dumps({"sha256": "g" * 64}).encode(),
    b"\xff",
    b"[" * 3000 + b"]" * 3000,
    json.dumps({"sha256": "a" * 64}).encode().ljust(16 * 1024 + 1, b" "),
], ids=["json", "non-object", "non-string", "non-hex", "encoding", "depth", "size"])
def test_read_installed_pack_sha256_rejects_invalid_receipts(tmp_path, payload):
    (tmp_path / ".pack-receipt.json").write_bytes(payload)
    assert read_installed_pack_sha256(tmp_path) == ""


def test_read_installed_pack_sha256_rejects_non_regular_receipt(tmp_path):
    (tmp_path / ".pack-receipt.json").mkdir()
    assert read_installed_pack_sha256(tmp_path) == ""


def test_read_installed_pack_sha256_rejects_receipt_symlink(tmp_path, monkeypatch):
    target = tmp_path / "outside.json"
    target.write_text(json.dumps({"sha256": "a" * 64}), encoding="utf-8")
    receipt = tmp_path / ".pack-receipt.json"
    try:
        receipt.symlink_to(target)
    except (OSError, NotImplementedError):
        # Windows can deny symlink creation without developer mode.
        receipt.write_bytes(target.read_bytes())
        lstat = Path.lstat

        def symlink_lstat(path):
            if path == receipt:
                return SimpleNamespace(st_mode=stat.S_IFLNK)
            return lstat(path)

        monkeypatch.setattr(Path, "lstat", symlink_lstat)
    assert read_installed_pack_sha256(tmp_path) == ""


@pytest.mark.parametrize("linked_entry", ["pack", "receipt"])
def test_read_installed_pack_sha256_rejects_reparse_point(tmp_path, monkeypatch, linked_entry):
    receipt = tmp_path / ".pack-receipt.json"
    receipt.write_text(json.dumps({"sha256": "a" * 64}), encoding="utf-8")
    linked_path = tmp_path if linked_entry == "pack" else receipt
    lstat = Path.lstat

    def reparse_lstat(path):
        info = lstat(path)
        if path == linked_path:
            return SimpleNamespace(st_mode=info.st_mode, st_size=info.st_size,
                                   st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return info

    monkeypatch.setattr(Path, "lstat", reparse_lstat)
    assert read_installed_pack_sha256(tmp_path) == ""


def test_legacy_hd_controller_update_detection(tmp_path):
    pack = tmp_path / "ziling"
    pack.mkdir()
    (pack / "pet.json").write_text("{}", encoding="utf-8")
    sha256 = "ab" * 32
    entry = HdPackEntry("ziling", "紫灵", sha256=sha256)
    hd = HdPackController(hd_root=tmp_path)
    assert hd.is_installed("ziling")
    assert not hd.has_update("ziling")
    assert hd.updatable_pet_ids() == ()
    hd._on_catalog_finished(True, (entry,), "", False)
    assert hd.installed_sha256("ziling") == ""
    assert hd.has_update("ziling")
    assert hd.updatable_pet_ids() == ("ziling",)
    assert not hd.has_update("shiyi")
    assert not pack_has_update(None, sha256)

    (pack / ".pack-receipt.json").write_text(json.dumps({"sha256": sha256.upper()}), encoding="utf-8")
    assert hd.installed_sha256("ziling") == sha256
    assert not hd.has_update("ziling")
    hd._on_catalog_finished(True, (replace(entry, sha256="cd" * 32),), "", False)
    assert hd.has_update("ziling")
    hd._on_catalog_finished(True, (replace(entry, sha256=""),), "", False)
    assert not hd.has_update("ziling")


@pytest.mark.parametrize("fresh_source,same_second", [
    ("legacy", True),
    ("store", False),
], ids=["legacy-breaks-timestamp-tie", "store-publication-outweighs-late-legacy-fetch"])
def test_inherited_hd_update_uses_current_archive_from_either_catalog(
    qtbot, local_hd_backend, tmp_path, fresh_source, same_second,
):
    base_url, server = local_hd_backend
    pid = "songyu"
    first_time = "2026-11-01T12:00:00+08:00"

    def publish(version, updated_at, fps):
        manifest = dynamic_manifest(pid)
        manifest.update(pixelRatio=2.0, description=f"HD revision {version}")
        directory = write_manifest(tmp_path / version, manifest)
        write_fixture_atlases(directory, manifest)
        filename = f"{pid}-{version}.zip"
        path = server.hd_packs.hd_dir / filename
        with zipfile.ZipFile(path, "w") as archive:
            for asset in sorted(directory.iterdir()):
                archive.write(asset, f"{pid}/{asset.name}")
        [metadata] = server.hd_packs.upsert_pack({
            "pet_id": pid, "display_name": "宋玉", "version": version, "fps": fps,
            "filename": filename, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "updated_at": updated_at,
        }, base_url)
        return HdPackEntry.from_dict(metadata, base_url)

    original = publish("1.0.0", first_time, 24)
    server.pet_store.upsert_pet({"pet_id": pid, "display_name": "宋玉"}, base_url)
    hd = HdPackController(server_url=base_url, hd_root=tmp_path / "hd")
    store = PetStoreController(server_url=base_url, hd_root=hd.hd_root, user_pets_root=tmp_path / "pets")
    store.bind_hd_controller(hd)
    try:
        assert hd.refresh_catalog()
        assert store.refresh_catalog()
        qtbot.waitUntil(lambda: hd.catalog_loaded and store.catalog_loaded, timeout=6000)
        with qtbot.waitSignal(hd.packInstalled, timeout=6000):
            assert hd.download_pack(pid)
        assert hd.installed_sha256(pid) == original.sha256
        assert not hd.has_update(pid) and not store.has_update(pid, "hd")

        revised = publish("2.0.0", first_time if same_second else "2026-11-01T04:01:00Z", 30)
        assert not (server.hd_packs.hd_dir / original.filename).exists()
        if fresh_source == "legacy":
            assert hd.refresh_catalog()
            qtbot.waitUntil(lambda: not hd.catalog_loading, timeout=6000)
            update_signal = store.packInstalled
            update_pack = lambda: store.download_variant(pid, "hd")
        else:
            assert store.refresh_catalog()
            qtbot.waitUntil(lambda: not store.catalog_loading, timeout=6000)
            # An older catalog response reaches the Qt thread after the new publication.
            hd._on_catalog_finished(True, (original,), "", True)
            update_signal = hd.packInstalled
            update_pack = lambda: hd.download_pack(pid)

        assert hd.has_update(pid) and store.has_update(pid, "hd")
        assert hd.catalog == (revised,)
        [store_entry] = store.catalog
        variant = store_entry.variants["hd"]
        assert (variant.sha256, variant.download_url, variant.fps, variant.size_bytes) == (
            revised.sha256, revised.download_url, revised.fps, revised.size_bytes,
        )
        with qtbot.waitSignal(update_signal, timeout=6000):
            assert update_pack()
        assert hd.installed_sha256(pid) == store.installed_sha256(pid, "hd") == revised.sha256
        assert not hd.has_update(pid) and not store.has_update(pid, "hd")
    finally:
        store.shutdown()
        hd.shutdown()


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
    operations = []
    hd_controller.packInstalled.connect(
        lambda pet_id: operations.append(hd_controller.task_for(pet_id).is_update)
    )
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
        receipt = hd_root / "shiyi" / ".pack-receipt.json"
        receipt_data = json.loads(receipt.read_text(encoding="utf-8"))
        assert valid_install_transaction_id(receipt_data.pop("transaction_id"))
        assert receipt_data == {
            "sha256": sha_hex, "size_bytes": size_bytes,
            "installed_size_bytes": sum(f.stat().st_size for f in receipt.parent.iterdir() if f != receipt),
        }
        assert hd_controller.installed_sha256("shiyi") == sha_hex
        assert not hd_controller.has_update("shiyi")

        # Verify 2x HiDPI renders at the EXACT SAME logical size!
        assert app.catalog.pixel_ratio == 2.0
        assert app.catalog.base_body_size(app.catalog.default_form) == default_size
        assert (app.window.width(), app.window.height()) == default_window_size
        assert "shiyi" in app.settings.hd_pack_pets

        # Files installed by earlier versions contain the pack but no receipt.
        receipt.unlink()
        assert hd_controller.has_update("shiyi")
        with qtbot.waitSignal(hd_controller.packInstalled, timeout=10000):
            assert hd_controller.download_pack("shiyi")
            assert hd_controller.task_for("shiyi").message == "正在更新 十一 高清资源包…"
        assert operations == [False, True]
        assert hd_controller.task_for("shiyi").phase == "idle"
        assert not hd_controller.task_for("shiyi").message
        assert not hd_controller.task_for("shiyi").is_update
        assert not hd_controller.has_update("shiyi")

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
        assert remove_btn.text() == "确认删除？" and app.catalog.is_hd_pack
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
    from shiyi_desktop_pet.async_preloader import AsyncAtlasPreloader, PreloadCancelled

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
        qtbot.waitUntil(lambda: any(gen == gen2 for gen, _, _ in completed), timeout=3000)
        stale_events = [item for item in completed if item[0] == gen1]
        fresh_events = [item for item in completed if item[0] == gen2]
        assert fresh_events == [(gen2, "fresh", None)]
        assert all(isinstance(err, PreloadCancelled) for _, _, err in stale_events)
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

def test_zip_limits_apply_to_entries_declared_and_streamed_size(tmp_path, monkeypatch):
    from shiyi_desktop_pet import hd_pack_service as packs
    path = tmp_path / "pack.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("tiny/file.dat", b"data")
    def extract(name):
        stage = tmp_path / name
        stage.mkdir()
        packs._safe_extract_pet_zip(path, stage, "tiny", is_bundled=False, pack_name="test")
    monkeypatch.setattr(packs, "_MAX_ZIP_ENTRIES", 0)
    with pytest.raises(ValueError, match="archive limits"):
        extract("entries")
    monkeypatch.setattr(packs, "_MAX_ZIP_ENTRIES", 1)
    monkeypatch.setattr(packs, "_MAX_EXTRACTED_BYTES", 3)
    with pytest.raises(ValueError, match="archive limits"):
        extract("declared")
    monkeypatch.setattr(packs, "_MAX_EXTRACTED_BYTES", 4)
    monkeypatch.setattr(zipfile.ZipFile, "open", lambda *args: io.BytesIO(b"12345"))
    with pytest.raises(ValueError, match="extraction limit"):
        extract("stream")
    assert (tmp_path / "stream/tiny/file.dat").stat().st_size == 0


def test_cleanup_previous_pack_preserves_legacy_copy_without_commit_evidence(tmp_path):
    from shiyi_desktop_pet.hd_pack_service import cleanup_previous_packs
    backup = tmp_path / ".previous-cat-01234567"
    backup.mkdir()
    (backup / "pet.json").write_text('{"id":"cat"}')
    cleanup_previous_packs(tmp_path)
    assert backup.exists()
    target = tmp_path / "cat"
    target.mkdir()
    (target / "pet.json").write_text('{"id":"cat"}')
    (target / ".pack-receipt.json").write_text(json.dumps({"sha256": "a" * 64}))
    cleanup_previous_packs(tmp_path)
    assert backup.is_dir()  # A receipt alone cannot rescue a broken installation.
    manifest = dynamic_manifest("cat")
    (target / "pet.json").write_text(json.dumps(manifest), encoding="utf-8")
    write_fixture_atlases(target, manifest)
    cleanup_previous_packs(tmp_path)
    assert target.is_dir() and backup.is_dir()  # A validated successor still needs settings commit evidence.

def test_hd_progress_throttles_and_preserves_large_counters(qapp, tmp_path, monkeypatch):
    from shiyi_desktop_pet import hd_pack_service as packs

    total = 2**33
    now = [0.0]
    def install(entry, root, *, progress_cb, **kwargs):
        for tick in range(251):
            now[0] = tick / 1000
            progress_cb(tick, total)
        progress_cb(total, total)

    hd = HdPackController(hd_root=tmp_path, installer=install)
    monkeypatch.setattr(packs, "time", SimpleNamespace(monotonic=lambda: now[0]))
    samples = []
    hd._taskProgress.connect(lambda pet, done, size: samples.append((done, size)))
    hd._run_download(HdPackEntry("cat", "Cat"), tmp_path, threading.Event())
    assert samples == [(0, total), (100, total), (200, total), (total, total)]
    hd.shutdown()



def _assert_download_reinstall_preserves_predecessor(qtbot, storage, install, asset_name, archive_sha):
    from shiyi_desktop_pet.hd_pack_service import _pack_swap_busy

    def hashes(root):
        return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in root.rglob("*") if path.is_file()}

    installed = install()
    assert read_installed_pack_sha256(installed) == archive_sha
    asset = installed / asset_name
    original = asset.read_bytes()
    edited = bytes((original[0] ^ 1,)) + original[1:]
    asset.write_bytes(edited)
    personal = installed / "custom"
    (personal / "empty").mkdir(parents=True)
    (personal / "notes.txt").write_bytes(b"user-owned notes")
    independent = installed.parent / "independent.txt"
    independent.write_bytes(b"independent user file")
    predecessor_hashes = hashes(installed)
    # The receipt still describes the original download despite the local edits.
    assert read_installed_pack_sha256(installed) == archive_sha

    assert install() == installed
    qtbot.waitUntil(lambda: not _pack_swap_busy(installed))
    assert asset.read_bytes() == original and not personal.exists()
    assert read_installed_pack_sha256(installed) == archive_sha
    assert independent.read_bytes() == b"independent user file"
    assert set(installed.parent.iterdir()) == {installed, independent}

    vault = storage / ".desktop-companion-preserved"
    [manifest] = vault.rglob("manifest.json")
    assert not manifest.is_relative_to(installed.parent)
    record = json.loads(manifest.read_bytes())
    assert Path(record["original"]) == installed
    assert record["verified"]
    assert {name: sha for name, sha in record["inventory"].items() if sha is not None} == predecessor_hashes
    backup = manifest.parent / "original"
    assert hashes(backup) == predecessor_hashes
    assert (backup / "custom" / "empty").is_dir()


def test_v01_hd_download_preserves_modified_predecessor(qtbot, tmp_path, local_hd_backend):
    base_url, server = local_hd_backend
    pet_id = "songyu"
    manifest = dynamic_manifest(pet_id)
    manifest["pixelRatio"] = 2.0
    directory = write_manifest(tmp_path / "source", manifest)
    write_fixture_atlases(directory, manifest)
    archive_path = server.hd_packs.hd_dir / "songyu-hd.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        for asset in sorted(directory.iterdir()):
            archive.write(asset, f"{pet_id}/{asset.name}")
    sha = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    [published] = server.hd_packs.upsert_pack({
        "pet_id": pet_id, "display_name": "宋玉", "filename": archive_path.name, "sha256": sha,
    }, base_url)
    entry = HdPackEntry.from_dict(published, base_url)
    storage = tmp_path / "storage"
    _assert_download_reinstall_preserves_predecessor(
        qtbot, storage, lambda: download_and_install_hd_pack(entry, storage / "hd-packs"),
        "spritesheet.webp", sha,
    )
