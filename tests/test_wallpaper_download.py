"""Tests for lossless 4K character wallpaper server route, client download, and Songyu Hub buttons."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import http.cookiejar
import json
from pathlib import Path
import threading
import urllib.request

import pytest
from PySide6.QtWidgets import QAbstractButton

from app_support import FakeHook, FakeStartup, FakeTray, MemorySettingsStore, _StaticPetRegistry
from server.desktop_companion_server.app import ServerConfig, create_server
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.wallpaper_service import (
    WallpaperAsset,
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
