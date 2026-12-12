"""End-to-end tests for modular Addon Packs (16:9 wide spells) and standalone Music Packs."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import http.client
import io
import json
from pathlib import Path
import threading
import zipfile

from PIL import Image
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
import pytest

from shiyi_desktop_pet.addon_pack import apply_addon_pack, apply_installed_addons
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.async_preloader import scale_surface, surface_sizes
from shiyi_desktop_pet.modular_pack_service import (
    AddonPackController,
    AddonPackEntry,
    MusicPackController,
    MusicPackEntry,
    download_and_install_addon_pack,
    download_and_install_music_pack,
    fetch_addon_pack_catalog,
    fetch_music_pack_catalog,
)
from shiyi_desktop_pet.music_controller import MusicController
from shiyi_desktop_pet.music_pack import (
    UserMusicLibrary,
    load_available_music_library,
    load_installed_music_packs,
)
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.storage_service import measure_storage_usage

from test_pet_store import backend
from desktop_companion_server.app import CompanionServerApp, ServerConfig, create_server


def _write_webp(path: Path, width: int, height: int, rgba=(180, 140, 220, 255)) -> None:
    img = Image.new("RGBA", (width, height), rgba)
    img.putpixel((0, 0), (0, 0, 0, 0))
    img.save(path, "WEBP", lossless=True)


def _make_base_pet(pet_dir: Path, pet_id: str = "demo") -> Path:
    pet_dir.mkdir(parents=True, exist_ok=True)
    _write_webp(pet_dir / "main_r0.webp", 256, 128)
    _write_webp(pet_dir / "main_r1.webp", 256, 128)
    manifest = {
        "spriteVersionNumber": 4,
        "id": pet_id,
        "displayName": "演示灵伴",
        "description": "模块化测试角色",
        "pixelRatio": 2.0,
        "iconFrame": {"atlas": "main", "row": 0, "column": 0},
        "atlases": {
            "main": {
                "path": "main_r0.webp",
                "cellWidth": 128,
                "cellHeight": 128,
                "rowStrips": ["main_r0.webp", "main_r1.webp"],
            }
        },
        "defaultForm": "default",
        "forms": {
            "default": {
                "label": "常服",
                "idleAction": "idle",
                "moveRightAction": "moveRight",
                "moveLeftAction": "moveLeft",
                "representativeAction": "idle",
                "interactionActions": ["wave"],
                "allowWander": False,
            }
        },
        "actions": {
            "idle": {
                "label": "待机",
                "role": "idle",
                "frameCount": 2,
                "frameMs": 120,
                "loop": True,
                "autoplayWeight": 0,
                "layers": [{"atlas": "main", "row": 0, "startColumn": 0, "anchorX": 64, "anchorY": 120, "hitTest": True}],
            },
            "moveRight": {
                "label": "向右",
                "role": "move",
                "direction": "right",
                "frameCount": 2,
                "frameMs": 120,
                "loop": True,
                "autoplayWeight": 0,
                "layers": [{"atlas": "main", "row": 0, "startColumn": 0, "anchorX": 64, "anchorY": 120, "hitTest": True}],
            },
            "moveLeft": {
                "label": "向左",
                "role": "move",
                "direction": "left",
                "frameCount": 2,
                "frameMs": 120,
                "loop": True,
                "autoplayWeight": 0,
                "layers": [{"atlas": "main", "row": 0, "startColumn": 0, "anchorX": 64, "anchorY": 120, "hitTest": True}],
            },
            "wave": {
                "label": "招手",
                "role": "interaction",
                "frameCount": 2,
                "frameMs": 100,
                "loop": False,
                "repeatCount": 1,
                "autoplayWeight": 10,
                "layers": [{"atlas": "main", "row": 1, "startColumn": 0, "anchorX": 64, "anchorY": 120, "hitTest": True}],
            },
        },
    }
    (pet_dir / "pet.json").write_text(json.dumps(manifest), encoding="utf-8")
    return pet_dir


def _make_wide_addon_zip(
    tmp_path: Path,
    pet_id: str = "demo",
    addon_id: str = "wide-spells",
    *,
    cell_size: tuple[int, int] = (320, 180),
    anchor: tuple[int, int] = (160, 170),
    frame_ms: int = 42,
) -> tuple[Path, str, int]:
    stage = tmp_path / f"stage-{addon_id}"
    stage.mkdir(parents=True, exist_ok=True)
    width, height = cell_size
    _write_webp(stage / "wide_r0.webp", 2 * width, height, (90, 40, 160, 255))
    addon_json = {
        "schemaVersion": 1,
        "petId": pet_id,
        "addonId": addon_id,
        "displayName": "16:9 横幅大招扩展包",
        "description": "宽幅大招测试扩展",
        "category": "wide-spells",
        "version": "1.0.0",
        "pixelRatio": 2.0,
        "atlases": {
            "wide": {
                "path": "wide_r0.webp",
                "cellWidth": width,
                "cellHeight": height,
                "rowStrips": ["wide_r0.webp"],
            }
        },
        "actions": {
            "cosmicUltimate": {
                "label": "轮回神光",
                "role": "interaction",
                "frameCount": 2,
                "frameMs": frame_ms,
                "loop": False,
                "repeatCount": 1,
                "showInMenu": True,
                "autoplayWeight": 15,
                "layers": [{"atlas": "wide", "row": 0, "startColumn": 0, "anchorX": anchor[0], "anchorY": anchor[1], "hitTest": True}],
            }
        },
        "formAdditions": {"default": {"interactionActions": ["cosmicUltimate"]}},
        "sequences": {
            "grandFinale": {
                "label": "终极三幕演出",
                "showInMenu": True,
                "steps": [{"action": "cosmicUltimate", "repeatCount": 1, "holdMs": 0, "safeStopAfter": True}],
            }
        },
    }
    (stage / "addon.json").write_text(json.dumps(addon_json), encoding="utf-8")
    zip_path = tmp_path / f"{pet_id}-{addon_id}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in stage.iterdir():
            zf.write(p, f"{addon_id}/{p.name}")
    sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    return zip_path, sha, zip_path.stat().st_size


def _make_music_pack_zip(tmp_path: Path, pack_id: str = "rmji-ost") -> tuple[Path, str, int]:
    stage = tmp_path / f"stage-{pack_id}"
    stage.mkdir(parents=True, exist_ok=True)
    (stage / "track01.m4a").write_bytes(b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 128)
    (stage / "track02.m4a").write_bytes(b"\x00\x00\x00\x20ftypM4A " + b"\x01" * 128)
    catalog = {
        "schemaVersion": 1,
        "displayName": "《凡人修仙传》官方原声曲库",
        "description": "测试音乐包",
        "tracks": [
            {"id": "rmji_01", "file": "track01.m4a", "title": "不凡", "artist": "官方", "category": "vocal", "durationMs": 180000},
            {"id": "rmji_02", "file": "track02.m4a", "title": "修仙路", "artist": "官方", "category": "ost", "durationMs": 210000},
        ],
    }
    (stage / "music_catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
    zip_path = tmp_path / f"{pack_id}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in stage.iterdir():
            zf.write(p, f"{pack_id}/{p.name}")
    sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    return zip_path, sha, zip_path.stat().st_size


def test_addon_pack_overlay_and_storage_measurement(tmp_path: Path):
    bundled = tmp_path / "bundled"
    user_pets = tmp_path / "storage" / "pets"
    addon_root = tmp_path / "storage" / "addon-packs"
    music_root = tmp_path / "storage" / "music-packs"
    _make_base_pet(bundled / "demo", "demo")

    reg = PetRegistry(bundled, user_pets, addon_root=addon_root)
    snap_base = reg.refresh()
    assert not snap_base.issues
    pet_base = snap_base.by_id("demo")
    assert pet_base is not None
    assert {a.key for a in pet_base.actions} == {"idle", "moveRight", "moveLeft", "wave"}
    assert pet_base.installed_addons == ()

    # Install addon under addon-packs/demo/wide-spells
    addon_zip, _, _ = _make_wide_addon_zip(tmp_path, "demo", "wide-spells")
    with zipfile.ZipFile(addon_zip) as zf:
        zf.extractall(addon_root / "demo")
    music_zip, _, _ = _make_music_pack_zip(tmp_path, "rmji-ost")
    with zipfile.ZipFile(music_zip) as zf:
        zf.extractall(music_root)

    snap_full = reg.refresh()
    assert not snap_full.issues
    pet_full = snap_full.by_id("demo")
    assert pet_full is not None
    assert {a.key for a in pet_full.actions} == {"idle", "moveRight", "moveLeft", "wave", "cosmicUltimate"}
    assert pet_full.installed_addons == ("wide-spells",)
    assert any(s.key == "grandFinale" for s in pet_full.sequences)

    cat = AnimationCatalog.load_definition(pet_full)
    assert cat.showcase_actions() == ("wave", "cosmicUltimate")
    frame = cat.rendered_frame("cosmicUltimate", 0, "full").body_image
    assert (frame.width(), frame.height()) == (320, 180)

    usage = measure_storage_usage(tmp_path / "storage")
    assert usage.addon_bytes > 0
    assert usage.music_bytes > 0
    assert usage.pack_count == 2


@pytest.mark.parametrize("failure", ["header", "geometry", "sequence"])
def test_invalid_addon_does_not_hide_healthy_addon_or_hd_pet(tmp_path: Path, failure: str):
    bundled, hd_root, addon_root = (tmp_path / name for name in ("bundled", "hd", "addons"))
    _make_base_pet(bundled / "demo")
    _make_base_pet(hd_root / "demo")
    for addon_id in ("broken-spells", "wide-spells"):
        addon_zip, _, _ = _make_wide_addon_zip(tmp_path, addon_id=addon_id)
        with zipfile.ZipFile(addon_zip) as archive:
            archive.extractall(addon_root / "demo")
    broken = addon_root / "demo" / "broken-spells"
    if failure == "header":
        (broken / "wide_r0.webp").write_bytes(b"this WebP is corrupt")
    else:
        path = broken / "addon.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if failure == "geometry":
            manifest["actions"]["cosmicUltimate"]["layers"][0]["startColumn"] = 2
        else:
            manifest["sequences"]["grandFinale"]["steps"][0]["action"] = "missingAction"
        path.write_text(json.dumps(manifest), encoding="utf-8")

    registry = PetRegistry(
        bundled, None, addon_root=addon_root, hd_root=hd_root,
        hd_enabled_supplier=lambda: frozenset({"demo"}),
    )
    snapshot = registry.refresh()
    pet = snapshot.by_id("demo")
    assert (pet.pack_tier, pet.installed_addons) == ("hd", ("wide-spells",))
    assert snapshot.scan_complete
    assert not snapshot.unavailable_pet_ids
    assert [issue.pet_directory for issue in snapshot.issues] == [broken]


@pytest.mark.parametrize("base_ratio", [1.0, 1.5, 3.0], ids=["standard", "hd", "uhd"])
def test_wide_addon_renders_at_native_ratio_across_base_tiers(tmp_path, monkeypatch, base_ratio):
    bundled = tmp_path / "bundled"
    _make_base_pet(bundled / "demo")
    base = PetRegistry(bundled, None).refresh().by_id("demo")
    _make_wide_addon_zip(tmp_path, cell_size=(2560, 1440), anchor=(1280, 1440), frame_ms=17)
    merged = apply_addon_pack(replace(base, pixel_ratio=base_ratio), tmp_path / "stage-wide-spells")
    catalog = AnimationCatalog.load_definition(merged)
    action = "cosmicUltimate"
    assert catalog.definition(action).pixel_ratio == 2.0
    assert catalog.definition(action).layers[0].scale_percent == 100
    assert catalog.streams_action(action)
    assert catalog.needs_async_preload(action)

    def unexpected_scale(*args, **kwargs):
        pytest.fail("native addon frames must not call QImage.scaled")

    monkeypatch.setattr(QImage, "scaled", unexpected_scale)
    for frame in (catalog.preload_frame(action, 0), catalog.rendered_frame(action, 1)):
        assert (frame.image.width(), frame.image.height()) == (2560, 1440)
        assert frame.pixel_ratio == 2.0
        assert surface_sizes(frame, 100, 2.0) == (1280, 720, 2560, 1440)
        assert (frame.anchor.x() / frame.pixel_ratio, frame.anchor.y() / frame.pixel_ratio) == (640, 720)
        assert scale_surface(frame, 100, 2.0).devicePixelRatio() == 2.0


def test_addon_preserves_authored_offsets_and_can_sequence_base_actions(tmp_path: Path):
    bundled = tmp_path / "bundled"
    _make_base_pet(bundled / "demo")
    base = PetRegistry(bundled, None).refresh().by_id("demo")
    _make_wide_addon_zip(tmp_path)
    staged = tmp_path / "stage-wide-spells"
    path = staged / "addon.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["pixelRatio"] = 4
    manifest["actions"]["cosmicUltimate"]["layers"][0].update(offsetX=16, offsetY=-24)
    steps = manifest["sequences"]["grandFinale"]["steps"]
    steps.insert(0, {**steps[0], "action": "wave"})
    path.write_text(json.dumps(manifest), encoding="utf-8")

    merged = apply_addon_pack(base, staged)

    action = next(action for action in merged.actions if action.key == "cosmicUltimate")
    layer = action.layers[0]
    assert action.pixel_ratio == 4.0
    assert (layer.scale_percent, layer.offset_x, layer.offset_y) == (100, 16, -24)
    frame = AnimationCatalog.load_definition(merged).rendered_frame(action.key, 0)
    assert surface_sizes(frame, 100, 1.0)[:2] == (80, 45)
    assert (frame.anchor.x() / frame.pixel_ratio, frame.anchor.y() / frame.pixel_ratio) == (36, 48.5)
    assert [step.action_id for step in merged.sequences[0].steps] == ["wave", "cosmicUltimate"]


def test_broken_atlas_is_rejected_before_replacing_installed_addon(tmp_path: Path, monkeypatch):
    addon, digest, size = _make_wide_addon_zip(tmp_path)
    entry = AddonPackEntry(
        pet_id="demo", addon_id="wide-spells", display_name="Wide spells", category="wide-spells",
        version="1", description="", filename=addon.name, download_url="https://example.test/addon.zip",
        sha256=digest, size_bytes=size,
    )
    monkeypatch.setattr(
        "shiyi_desktop_pet.modular_pack_service.urlopen", lambda *args, **kwargs: io.BytesIO(addon.read_bytes()),
    )
    addon_root = tmp_path / "installed"
    target = download_and_install_addon_pack(entry, addon_root)
    receipt = (target / ".pack-receipt.json").read_bytes()
    good_image = (target / "wide_r0.webp").read_bytes()
    with zipfile.ZipFile(addon, "w") as archive:
        archive.write(target / "addon.json", "wide-spells/addon.json")
        archive.writestr("wide-spells/wide_r0.webp", b"this WebP is corrupt")
    bad_entry = replace(entry, sha256=hashlib.sha256(addon.read_bytes()).hexdigest(), size_bytes=addon.stat().st_size)

    with pytest.raises(ValueError, match="could not be decoded as WebP"):
        download_and_install_addon_pack(bad_entry, addon_root)

    assert (target / ".pack-receipt.json").read_bytes() == receipt
    assert (target / "wide_r0.webp").read_bytes() == good_image


def test_storage_migration_blocks_new_addon_and_music_writes(tmp_path: Path):
    addons = AddonPackController(addon_root=tmp_path / "addons")
    music = MusicPackController(music_packs_root=tmp_path / "music")
    addon = addons.addon_root / "demo" / "wide-spells"
    music_pack = music.music_packs_root / "ost"
    addon.mkdir(parents=True)
    music_pack.mkdir(parents=True)
    addons.storage_switch_in_progress = music.storage_switch_in_progress = lambda: True

    addons.start_download("demo", "wide-spells")
    music.start_download("ost")

    assert addons.task_for("demo", "wide-spells").phase == "idle"
    assert music.task_for("ost").phase == "idle"
    assert not addons.remove_pack("demo", "wide-spells")
    assert not music.remove_pack("ost")
    assert addon.is_dir() and music_pack.is_dir()


def test_music_pack_hot_reload_and_custom_import_without_pack(tmp_path: Path):
    _ = QApplication.instance() or QApplication([])
    music_packs_root = tmp_path / "music-packs"
    user_lib = UserMusicLibrary(tmp_path / "user-music")

    # Initially empty (slim installer with no music pack downloaded yet)
    initial = load_available_music_library(music_packs_root, include_bundled_fallback=False)
    assert initial == ()
    ctrl = MusicController(user_lib, builtin_tracks=initial, backend_factory=lambda _: None)
    ctrl.sync_context("demo", "default", None)
    assert not ctrl.has_music

    # User custom track import still works even without any official music pack!
    sample = tmp_path / "local_song.m4a"
    sample.write_bytes(b"\x00\x00\x00\x20ftypM4A " + b"\x02" * 64)
    imported = ctrl.import_tracks([sample])
    assert len(imported) == 1
    assert ctrl.has_music

    # Install modular music pack and hot-reload in place
    music_zip, _, _ = _make_music_pack_zip(tmp_path, "rmji-ost")
    with zipfile.ZipFile(music_zip) as zf:
        zf.extractall(music_packs_root)
    loaded = load_installed_music_packs(music_packs_root)
    assert len(loaded) == 2
    ctrl.set_builtin_tracks(loaded)
    assert len(ctrl.tracks) == 3  # 2 official + 1 user custom

    # Uninstall official music pack and hot-reload -> back to 1 user custom track
    ctrl.set_builtin_tracks(())
    assert len(ctrl.tracks) == 1


def test_server_and_client_end_to_end_addon_and_music_packs(tmp_path: Path):
    addon_zip, addon_sha, addon_size = _make_wide_addon_zip(tmp_path, "demo", "wide-spells")
    music_zip, music_sha, music_size = _make_music_pack_zip(tmp_path, "rmji-ost")

    cfg = ServerConfig(
        host="127.0.0.1",
        port=0,
        data_dir=tmp_path / "server-data",
        admin_password="secret-password",
        session_secret="test-secret",
    )
    server = create_server(cfg)
    host, port = server.server_address
    base_url = f"http://{host}:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Admin login
        conn = http.client.HTTPConnection(host, port, timeout=10)
        login_body = json.dumps({"password": "secret-password"}).encode("utf-8")
        conn.request("POST", "/admin/login", body=login_body, headers={"Content-Type": "application/json", "Content-Length": str(len(login_body))})
        resp = conn.getresponse()
        assert resp.status == 200
        cookie = resp.getheader("Set-Cookie").split(";", 1)[0]
        resp.read()

        # Upload + upsert addon pack
        raw_addon = addon_zip.read_bytes()
        conn.request("PUT", "/admin/api/addon-packs/upload/demo-wide-spells-v1.0.0.zip", body=raw_addon, headers={"Cookie": cookie, "Content-Length": str(len(raw_addon))})
        r = conn.getresponse()
        assert r.status == 200
        up_info = json.loads(r.read())
        assert up_info["sha256"] == addon_sha

        meta_addon = json.dumps({
            "pet_id": "demo",
            "addon_id": "wide-spells",
            "display_name": "16:9 横幅大招扩展包",
            "category": "wide-spells",
            "version": "1.0.0",
            "description": "测试宽幅扩展包",
            "action_count": 1,
            "resolution": "320×180",
            "filename": "demo-wide-spells-v1.0.0.zip",
        }).encode("utf-8")
        conn.request("POST", "/admin/api/addon-packs/upsert", body=meta_addon, headers={"Cookie": cookie, "Content-Type": "application/json", "Content-Length": str(len(meta_addon))})
        r = conn.getresponse()
        assert r.status == 200
        r.read()

        # Upload + upsert music pack
        raw_music = music_zip.read_bytes()
        conn.request("PUT", "/admin/api/music-packs/upload/rmji-ost-v1.0.0.zip", body=raw_music, headers={"Cookie": cookie, "Content-Length": str(len(raw_music))})
        r = conn.getresponse()
        assert r.status == 200
        assert json.loads(r.read())["sha256"] == music_sha

        meta_music = json.dumps({
            "pack_id": "rmji-ost",
            "display_name": "《凡人修仙传》官方原声曲库",
            "version": "1.0.0",
            "description": "42 首测试",
            "track_count": 2,
            "filename": "rmji-ost-v1.0.0.zip",
        }).encode("utf-8")
        conn.request("POST", "/admin/api/music-packs/upsert", body=meta_music, headers={"Cookie": cookie, "Content-Type": "application/json", "Content-Length": str(len(meta_music))})
        r = conn.getresponse()
        assert r.status == 200
        r.read()

        # Client fetches catalogs and downloads + verifies + installs both packs!
        addons = fetch_addon_pack_catalog(base_url)
        assert len(addons) == 1
        assert addons[0].pet_id == "demo"
        assert addons[0].addon_id == "wide-spells"
        assert addons[0].size_bytes == addon_size

        installed_addon = download_and_install_addon_pack(addons[0], tmp_path / "client" / "addon-packs", server_url=base_url)
        assert (installed_addon / "addon.json").is_file()
        assert (installed_addon / ".pack-receipt.json").is_file()

        musics = fetch_music_pack_catalog(base_url)
        assert len(musics) == 1
        assert musics[0].pack_id == "rmji-ost"
        assert musics[0].size_bytes == music_size

        installed_music = download_and_install_music_pack(musics[0], tmp_path / "client" / "music-packs", server_url=base_url)
        assert (installed_music / "music_catalog.json").is_file()
        assert len(load_installed_music_packs(tmp_path / "client" / "music-packs")) == 2

        # Delete via admin API
        conn.request("DELETE", "/admin/api/addon-packs/demo/wide-spells", headers={"Cookie": cookie})
        assert conn.getresponse().status == 200
        conn.close()
        assert fetch_addon_pack_catalog(base_url) == ()
    finally:
        server.shutdown()
        server.server_close()



@pytest.mark.parametrize("kind", ["addon", "music"])
def test_v01_modular_download_preserves_modified_predecessor(qtbot, tmp_path, backend, kind):
    from test_hd_packs import _assert_download_reinstall_preserves_predecessor

    base_url, server = backend
    storage = tmp_path / "storage"
    if kind == "addon":
        archive, sha, _ = _make_wide_addon_zip(tmp_path)
        (server.addon_packs.addon_dir / archive.name).write_bytes(archive.read_bytes())
        server.addon_packs.upsert_pack({
            "pet_id": "demo", "addon_id": "wide-spells", "filename": archive.name, "sha256": sha,
        }, base_url)
        [entry] = fetch_addon_pack_catalog(base_url)
        install = lambda: download_and_install_addon_pack(entry, storage / "addon-packs", server_url=base_url)
        asset = "wide_r0.webp"
    else:
        archive, sha, _ = _make_music_pack_zip(tmp_path)
        (server.music_packs.music_dir / archive.name).write_bytes(archive.read_bytes())
        server.music_packs.upsert_pack({
            "pack_id": "rmji-ost", "filename": archive.name, "sha256": sha,
        }, base_url)
        [entry] = fetch_music_pack_catalog(base_url)
        install = lambda: download_and_install_music_pack(entry, storage / "music-packs", server_url=base_url)
        asset = "track01.m4a"
    _assert_download_reinstall_preserves_predecessor(qtbot, storage, install, asset, sha)
