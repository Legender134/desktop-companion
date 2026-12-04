"""End-to-end tests for client auto-update, feedback submission, and Hub UI page."""

from __future__ import annotations

import gc
import hashlib
import json
from pathlib import Path
import sys
import threading
import urllib.request
import weakref

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QAbstractButton, QLabel, QLineEdit, QPlainTextEdit

from app_support import _controller
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.feedback_service import (
    FeedbackController,
    collect_sanitized_log_tail,
    sanitize_log_text,
)
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings, SettingsStore
from shiyi_desktop_pet.update_service import (
    ReleaseManifest,
    UpdateController,
    download_and_verify_installer,
    is_newer_version,
    parse_version,
)

_SERVER_PARENT = Path(__file__).resolve().parents[1] / "server"
if str(_SERVER_PARENT) not in sys.path:
    sys.path.insert(0, str(_SERVER_PARENT))

from desktop_companion_server.app import ServerConfig, create_server


class _PublishedRegistry:
    user_root = None

    def __init__(self, snapshot):
        self.snapshot = snapshot

    def refresh(self):
        return self.snapshot


@pytest.fixture
def local_backend(tmp_path: Path):
    cfg = ServerConfig(
        host="127.0.0.1",
        port=0,
        data_dir=tmp_path / "server_data",
        admin_password="secret-pw",
        session_secret="a" * 64,
        initial_version="3.0.0",
        rate_limit_max=20,
        rate_limit_window_sec=60,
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


def test_version_parsing_and_comparison():
    assert parse_version("3.0.0") == (3, 0, 0)
    assert parse_version("v3.1.2") == (3, 1, 2)
    assert is_newer_version("3.0.1", "3.0.0") is True
    assert is_newer_version("3.1", "3.0.9") is True
    assert is_newer_version("3.0.0", "3.0.0") is False
    assert is_newer_version("2.9.9", "3.0.0") is False


def test_auto_update_setting_round_trip(tmp_path: Path):
    store = SettingsStore(tmp_path / "settings.ini")
    assert store.load().auto_update_check_enabled is True
    store.save(AppSettings(auto_update_check_enabled=False))
    assert store.load().auto_update_check_enabled is False


def test_log_sanitization_redacts_windows_username(tmp_path: Path):
    log_file = tmp_path / "DesktopCompanion.log"
    log_file.write_text(
        "2026-12-04 INFO app: loading C:\\Users\\Alice\\AppData\\Local\\DesktopCompanion\\settings.ini\n",
        encoding="utf-8",
    )
    tail = collect_sanitized_log_tail(log_file)
    assert "Alice" not in tail
    assert r"C:\Users\<user>\AppData" in tail
    assert r"C:\Users\<user>\test" == sanitize_log_text(r"C:\Users\Bob\test")


def test_download_rejects_sha256_mismatch(local_backend, tmp_path: Path):
    base_url, server_app = local_backend
    payload = b"MZ-real-installer-content"
    (server_app.releases.releases_dir / "setup.exe").write_bytes(payload)
    bad_release = ReleaseManifest(
        version="3.1.0",
        download_url=f"{base_url}/downloads/setup.exe",
        filename="setup.exe",
        sha256="0" * 64,
        size_bytes=len(payload),
    )
    with pytest.raises(ValueError, match="SHA-256"):
        download_and_verify_installer(bad_release, tmp_path / "updates")
    assert not list((tmp_path / "updates").glob("*"))


def test_hub_updates_and_feedback_end_to_end(qapp, qtbot, local_backend, tmp_path: Path):
    base_url, server_app = local_backend
    snapshot = PetRegistry(resource_root() / "pets", None, validator=AnimationCatalog.load_definition).refresh()

    launched: list[Path] = []
    updater = UpdateController(
        server_url=base_url,
        current_version="3.0.0",
        updates_dir=tmp_path / "updates",
        installer_launcher=launched.append,
    )
    log_file = tmp_path / "DesktopCompanion.log"
    log_file.write_text("2026-12-04 INFO test: C:\\Users\\DemoUser\\pet.json\n", encoding="utf-8")
    feedback = FeedbackController(
        server_url=base_url,
        app_version="3.0.0",
        log_path=log_file,
    )

    controller, *_ = _controller(
        qapp,
        settings=AppSettings(pet_id="shiyi"),
        pet_registry=_PublishedRegistry(snapshot),
    )
    # Replace with test-wired controllers pointing to ephemeral local server
    controller.updater.shutdown()
    controller.feedback_client.shutdown()
    controller.updater = updater
    controller.feedback_client = feedback
    controller.updater.updateAvailable.connect(controller._on_update_available)

    try:
        hub = controller.ui.open_hub("updates_feedback")
        assert hub.page_key == "updates_feedback"
        assert not hub.update_badge.isVisible()

        # 1. Check when server is still on 3.0.0 -> up_to_date
        check_btn = hub.page.findChild(QAbstractButton, "checkUpdateButton")
        qtbot.mouseClick(check_btn, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: updater.snapshot.phase == "up_to_date", timeout=5000)
        assert hub.page.findChild(QLabel, "updateStatusTag").text() == "已是最新"

        # 2. Publish 3.1.0 installer on local backend and check again
        installer_bytes = b"MZ-installer-v3.1.0-" + (b"x" * 2048)
        installer_sha = hashlib.sha256(installer_bytes).hexdigest()
        (server_app.releases.releases_dir / "DesktopCompanion-Setup-3.1.0.exe").write_bytes(
            installer_bytes
        )
        server_app.releases.save_metadata(
            {
                "version": "3.1.0",
                "filename": "DesktopCompanion-Setup-3.1.0.exe",
                "notes": "- 自动更新测试版本\n- 修复已知问题",
                "sha256": installer_sha,
            },
            base_url,
        )

        qtbot.mouseClick(check_btn, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: updater.snapshot.phase == "available", timeout=5000)
        assert hub.update_badge.isVisible()
        assert hub.update_badge.text() == "新"
        assert "3.1.0" in hub.page.findChild(QLabel, "releaseTitle").text()
        assert any("3.1.0" in entry[1] for entry in controller.tray.messages)

        # 3. Download, verify SHA-256, and launch installer
        dl_btn = hub.page.findChild(QAbstractButton, "downloadUpdateButton")
        assert dl_btn.isVisible()
        qtbot.mouseClick(dl_btn, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: updater.snapshot.phase == "ready", timeout=5000)
        install_btn = hub.page.findChild(QAbstractButton, "installUpdateButton")
        assert install_btn.isVisible()
        qtbot.mouseClick(install_btn, Qt.MouseButton.LeftButton)
        assert len(launched) == 1
        assert launched[0].read_bytes() == installer_bytes

        # 4. Feedback draft is preserved while toggling auto-update setting
        content_edit = hub.page.findChild(QPlainTextEdit, "feedbackContent")
        contact_edit = hub.page.findChild(QLineEdit, "feedbackContact")
        content_edit.setPlainText("希望能增加一只新灵伴，非常喜欢当前的手感！")
        contact_edit.setText("qq:123456")

        auto_switch = hub.page.findChild(QAbstractButton, "auto_update_check_enabled")
        qtbot.mouseClick(auto_switch, Qt.MouseButton.LeftButton)
        assert controller.settings.auto_update_check_enabled is False
        # Draft text must remain untouched!
        assert "新灵伴" in content_edit.toPlainText()

        # 5. Select category pet_wish and submit feedback to local backend
        wish_btn = hub.page.findChild(QAbstractButton, "feedback_category_pet_wish")
        qtbot.mouseClick(wish_btn, Qt.MouseButton.LeftButton)
        submit_btn = hub.page.findChild(QAbstractButton, "submitFeedbackButton")
        qtbot.mouseClick(submit_btn, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: feedback.snapshot.last_ticket_id == 1, timeout=5000)
        assert content_edit.toPlainText() == ""
        assert "#1" in hub.page.findChild(QLabel, "feedbackStatus").text()

        # Verify persisted row in backend SQLite DB
        rows = server_app.feedback.list_items()["items"]
        assert len(rows) == 1
        assert rows[0]["category"] == "pet_wish"
        assert rows[0]["contact"] == "qq:123456"
        assert rows[0]["pet_id"] == "shiyi"
        assert "DemoUser" not in rows[0]["extra_info"]
        assert "<user>" in rows[0]["extra_info"]

        # 6. Verify HubWindow cleanly garbage-collects on close
        hub_ref = weakref.ref(hub)
        hub.close()
        qapp.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        gc.collect()
        assert not shiboken6.isValid(hub)
        del hub
        gc.collect()
        assert hub_ref() is None
    finally:
        controller.shutdown()
        controller.window.close()
