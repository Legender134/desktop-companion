"""End-to-end tests for client auto-update, feedback submission, and Hub UI page."""

from __future__ import annotations

from collections import Counter
import gc
import hashlib
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import subprocess
import sys
import threading
from urllib.error import HTTPError
from urllib.parse import quote, quote_plus
import urllib.request
import weakref

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QAbstractButton, QLabel, QLineEdit, QPlainTextEdit

from app_support import _controller
from shiyi_desktop_pet import diagnostic_redaction, logging_setup
from shiyi_desktop_pet._release_signing import public_key_from_seed, sign_release_manifest
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.diagnostic_redaction import (
    clear_registered_secrets,
    redact_sensitive_text,
    register_secret,
    registered_secrets_snapshot,
    sanitize_feedback_payload,
    unregister_secret,
)
from shiyi_desktop_pet.feedback_service import (
    FeedbackController,
    _LOG_TAIL_MARGIN_BYTES,
    collect_sanitized_log_tail,
    sanitize_log_text,
    submit_feedback,
)
from shiyi_desktop_pet.logging_setup import configure_logging, install_exception_hook
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.product import LOG_FILENAME
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.secret_store import create_default_secret_store
from shiyi_desktop_pet.settings import AppSettings, SettingsStore
from shiyi_desktop_pet.update_service import (
    DownloadCancelledError,
    ReleaseManifest,
    UpdateController,
    cleanup_update_artifacts,
    compute_delta_plan,
    download_and_verify_installer,
    download_delta_update,
    is_newer_version,
    launch_delta_apply_helper,
    launch_installer,
    parse_version,
)

_SERVER_PARENT = Path(__file__).resolve().parents[1] / "server"
if str(_SERVER_PARENT) not in sys.path:
    sys.path.insert(0, str(_SERVER_PARENT))

from desktop_companion_server.app import ReleaseStore, ServerConfig, create_server


_TEST_RELEASE_SEED = bytes(range(32))
_TEST_RELEASE_KEYS = {"test": public_key_from_seed(_TEST_RELEASE_SEED).hex()}


@pytest.fixture
def diagnostic_registry(monkeypatch):
    monkeypatch.setattr(diagnostic_redaction, "_SECRETS", Counter())
    monkeypatch.setattr(diagnostic_redaction, "_STORE_SECRETS", {})


@pytest.fixture
def diagnostic_logger(monkeypatch):
    logger = logging.Logger("shiyi_desktop_pet")
    monkeypatch.setitem(logging.Logger.manager.loggerDict, logger.name, logger)
    try:
        yield logger
    finally:
        for handler in logger.handlers[:]:
            logger.removeHandler(handler)
            handler.close()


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


def test_diagnostic_registry_redacts_raw_and_encoded_values(diagnostic_registry):
    secret = "registry-canary /+?=&demo"
    encoded = quote(secret, safe="")
    form_encoded = quote_plus(secret, safe="")
    register_secret(secret)
    register_secret(secret)
    assert secret in registered_secrets_snapshot()

    raw = f"keep before {secret} | {encoded} | {form_encoded} keep after"
    clean = redact_sensitive_text(raw)
    assert clean.startswith("keep before ") and clean.endswith(" keep after")
    assert "registry-canary" not in clean

    unregister_secret(secret)
    assert redact_sensitive_text(raw) == clean
    unregister_secret(secret)
    assert secret not in registered_secrets_snapshot()
    assert redact_sensitive_text(raw) == raw

    register_secret(secret)
    clear_registered_secrets()
    assert not registered_secrets_snapshot()


@pytest.mark.parametrize(
    "text, absent",
    [
        pytest.param("Authorization: Bearer header-canary-A9b42pQ", "header-canary-A9b42pQ", id="bearer"),
        pytest.param("https://demo.example/?api_key=query-canary-Np64qAd&mode=test", "query-canary-Np64qAd", id="query"),
        pytest.param("https://demo.example/?api_key=encoded-canary%2FNp64qAd&mode=test", "encoded-canary", id="encoded-query"),
        pytest.param("https://demo.example/?%61pi%5fkey=encoded-name-canary", "encoded-name-canary", id="encoded-name"),
        pytest.param('{"apiKey":\n  "json-canary value", "ok": true}', "json-canary", id="multiline-json"),
        pytest.param("x-api-key: header!#canary;end", "canary;end", id="header-punctuation"),
        pytest.param('password="assignment-canary Rv75gXe"', "assignment-canary Rv75gXe", id="assignment"),
        pytest.param("Cookie: sid=first-canary; id=second-canary", "second-canary", id="cookie"),
        pytest.param("https://demo-user:userinfo-canary@demo.example/", "userinfo-canary", id="url-userinfo"),
        pytest.param("sk-canaryOpenAIdZ18", "sk-canaryOpenAIdZ18", id="sk-provider-key"),
        pytest.param("ark-canaryProviderPd7", "ark-canaryProviderPd7", id="ark-provider-key"),
        pytest.param("AIzaCanaryProviderWt10", "AIzaCanaryProviderWt10", id="aiza-provider-key"),
    ],
)
def test_diagnostic_patterns_preserve_surrounding_text(diagnostic_registry, text, absent):
    clean = sanitize_log_text(f"keep before\n{text}\nkeep after")
    assert clean.startswith("keep before\n") and clean.endswith("\nkeep after")
    assert absent not in clean


def test_diagnostic_redaction_preserves_windows_username_compatibility(monkeypatch, diagnostic_registry):
    monkeypatch.setenv("USERNAME", "DiagnosticUser")
    clean = sanitize_log_text(r"C:\Users\OtherUser\test D:\workspace\DiagnosticUser\pet.json")
    assert clean == r"C:\Users\<user>\test D:\workspace\<user>\pet.json"


def test_diagnostic_file_logger_redacts_messages_and_chained_exceptions(
    tmp_path, diagnostic_registry, diagnostic_logger,
):
    store = create_default_secret_store(tmp_path / "secrets")
    origin = "https://diagnostic.example"
    store.set_secret("example", "file-canary-Zt7C4q13 /?", origin=origin)
    secret = store.get_secret("example", origin=origin)
    assert secret is not None
    logger = configure_logging(tmp_path)
    handler = next(handler for handler in logger.handlers if isinstance(handler, RotatingFileHandler))
    logger.info("ordinary diagnostic %s", secret)
    logger.warning(f"literal diagnostic {secret}")
    handler.doRollover()

    try:
        try:
            raise ValueError(f"inner diagnostic {secret}")
        except ValueError as error:
            raise RuntimeError(f"outer diagnostic {quote(secret, safe='')}") from error
    except RuntimeError:
        logger.exception("failed while formatting %s", secret)

    active = (tmp_path / LOG_FILENAME).read_bytes()
    rotated = (tmp_path / f"{LOG_FILENAME}.1").read_bytes()
    assert b"ordinary diagnostic" in rotated and b"literal diagnostic" in rotated
    assert b"failed while formatting" in active
    assert b"Traceback" in active
    assert b"ValueError: inner diagnostic" in active
    assert b"RuntimeError: outer diagnostic" in active
    assert b"file-canary-Zt7C4q13" not in active + rotated
    store.delete_secret("example")


def test_diagnostic_reconfigure_repairs_existing_file_handlers(tmp_path, diagnostic_registry, diagnostic_logger):
    secret = "reconfigure-canary-F40wG2"
    register_secret(secret)
    logger = configure_logging(tmp_path)
    target_handler = next(h for h in logger.handlers if isinstance(h, RotatingFileHandler))
    target_handler.setFormatter(logging.Formatter("target %(message)s"))
    extra_path = tmp_path / "attached-after-target.log"
    extra_handler = logging.FileHandler(extra_path, encoding="utf-8")
    extra_handler.setFormatter(logging.Formatter("extra %(message)s"))
    logger.addHandler(extra_handler)

    attached = tuple(logger.handlers)
    assert configure_logging(tmp_path) is logger
    assert tuple(logger.handlers) == attached
    logger.warning("reconfigured diagnostic %s", secret)
    for path in (tmp_path / LOG_FILENAME, extra_path):
        data = path.read_bytes()
        assert b"reconfigured diagnostic" in data
        assert secret.encode() not in data


def test_failed_log_write_keeps_record_and_exception_out_of_stderr(
    tmp_path, monkeypatch, capsys, diagnostic_registry, diagnostic_logger,
):
    secret = "synthetic-failed-write-canary"
    register_secret(secret)
    logger = configure_logging(tmp_path)
    handler = next(h for h in logger.handlers if isinstance(h, RotatingFileHandler))

    def fail_rollover(_record):
        raise OSError(secret)

    logger.warning("malformed %d", secret)
    monkeypatch.setattr(handler, "shouldRollover", fail_rollover)
    monkeypatch.setattr(logging, "raiseExceptions", True)
    logger.warning("failed write %s", secret)
    stderr = capsys.readouterr().err
    assert "could not write" in stderr
    assert secret not in stderr
    assert secret.encode() not in (tmp_path / LOG_FILENAME).read_bytes()


def test_diagnostic_exception_hooks_redact_main_and_worker_tracebacks(
    tmp_path, monkeypatch, capsys, diagnostic_registry, diagnostic_logger,
):
    secret = "hook-canary-A56QK0"
    register_secret(secret)
    monkeypatch.setattr(sys, "excepthook", sys.__excepthook__)
    monkeypatch.setattr(threading, "excepthook", threading.__excepthook__)
    monkeypatch.setattr(logging_setup.QTimer, "singleShot", lambda *_: None)
    logger = configure_logging(tmp_path)
    install_exception_hook(logger, hook_supplier=lambda: None, tray_supplier=lambda: None)

    try:
        raise ValueError(f"main diagnostic {secret}")
    except ValueError:
        sys.excepthook(*sys.exc_info())

    def fail_on_worker():
        raise RuntimeError(f"worker diagnostic {secret}")

    worker = threading.Thread(target=fail_on_worker, name="diagnostic-hook-test")
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive()
    data = (tmp_path / LOG_FILENAME).read_bytes()
    assert b"ValueError: main diagnostic" in data
    assert b"RuntimeError: worker diagnostic" in data
    assert secret.encode() not in data
    assert secret not in capsys.readouterr().err


def test_diagnostic_log_tail_redacts_before_character_and_line_limits(tmp_path, diagnostic_registry):
    secret = "begin-canary-Zp51\nend-canary-Hq72"
    register_secret(secret)
    log_path = tmp_path / LOG_FILENAME
    log_path.write_text(f"discard diagnostic\n{secret}\nkeep diagnostic", encoding="utf-8")

    line_tail = collect_sanitized_log_tail(log_path, max_lines=2)
    char_tail = collect_sanitized_log_tail(log_path, max_chars=len("end-canary-Hq72\nkeep diagnostic"))
    for tail in (line_tail, char_tail):
        assert tail.endswith("keep diagnostic")
        assert "discard diagnostic" not in tail
        assert "canary" not in tail
    assert len(line_tail.splitlines()) <= 2
    assert len(char_tail) <= len("end-canary-Hq72\nkeep diagnostic")


def test_diagnostic_log_tail_drops_incomplete_line_at_bounded_read_start(tmp_path, diagnostic_registry):
    max_chars = 80
    log_path = tmp_path / LOG_FILENAME
    keep = "keep complete diagnostic"
    # The bounded read starts inside the credential, beyond its recognizable header.
    credential = "A" * (_LOG_TAIL_MARGIN_BYTES + max_chars * 4) + "boundary-canary-Uh45"
    log_path.write_text(f"Authorization: Bearer {credential}\n{keep}\n", encoding="utf-8")

    assert collect_sanitized_log_tail(log_path, max_chars=max_chars) == keep

    # The cutoff can also hide the key introducing a pretty-printed JSON value.
    padding = " " * (_LOG_TAIL_MARGIN_BYTES + max_chars * 4)
    log_path.write_text(f'{{"password":{padding}\n"boundary-canary-Uh45"}}\n{keep}\n', encoding="utf-8")
    assert collect_sanitized_log_tail(log_path, max_chars=max_chars) == keep


def test_diagnostic_feedback_sanitizes_nested_payload_and_http_bytes(diagnostic_registry):
    secret = "http-canary-Ps62 /?"
    register_secret(secret)
    encoded = quote(secret, safe="")
    payload = {
        "category": "bug",
        "contact": f"qq:123456 {secret}",
        "content": f"问题仍可复现 {encoded}",
        "extra_info": {"log": [f"keep log {secret}", {"detail": encoded}], "count": 2},
    }
    expected = sanitize_feedback_payload(payload)
    assert "http-canary-Ps62" not in json.dumps(expected)
    assert payload["extra_info"]["log"][0] == f"keep log {secret}"

    def opener(request, *, timeout):
        assert request.get_method() == "POST"
        assert request.full_url == "https://diagnostic.example/api/v1/feedback"
        assert b"http-canary-Ps62" not in request.data
        sent = json.loads(request.data)
        assert sent == expected
        assert sent["category"] == "bug"
        assert sent["contact"].startswith("qq:123456 ")
        assert sent["content"].startswith("问题仍可复现 ")
        assert sent["extra_info"]["log"][0].startswith("keep log ")
        assert sent["extra_info"]["count"] == 2
        return io.BytesIO(b'{"ok": true, "id": 1}')

    assert submit_feedback("https://diagnostic.example", payload, opener=opener)["id"] == 1


def test_short_secret_preserves_feedback_fields_and_size_limit(qtbot, diagnostic_registry):
    # This credential is also part of the fixed field names "content" and "contact".
    register_secret("ont")
    bodies = []

    def opener(request, **kwargs):
        bodies.append(json.loads(request.data))
        return io.BytesIO(b'{"ok": true, "id": 7}')

    controller = FeedbackController(submitter=lambda url, data: submit_feedback(url, data, opener=opener))
    try:
        assert controller.submit(category="bug", content="message ont", contact="ont", include_diagnostics=False)
        qtbot.waitUntil(lambda: controller.snapshot.last_ticket_id == 7)
        assert bodies[0]["content"] == "message [REDACTED_SECRET]"
        assert bodies[0]["contact"] == "[REDACTED_SECRET]"
        assert not controller.submit(category="bug", content="X" * 3997 + "ont", include_diagnostics=False)
        assert "4000" in controller.snapshot.last_error
        assert len(bodies) == 1
    finally:
        controller.shutdown()


def test_diagnostic_feedback_controller_redacts_fields_before_truncation_and_failure_logs(
    qtbot, tmp_path, diagnostic_registry, diagnostic_logger,
):
    secret = "contact-canary-3xQ70b /?"
    failure_secret = "failure-canary-6Pc2L3"
    register_secret(secret)
    register_secret(failure_secret)
    log_dir = tmp_path / "logs"
    logger = configure_logging(log_dir)
    failure_log = io.StringIO()
    logger.addHandler(logging.StreamHandler(failure_log))
    diagnostic_path = tmp_path / "existing.log"
    diagnostic_path.write_text(f"existing log {secret}\n", encoding="utf-8")
    submitted = []

    def fail_submit(_server_url, payload):
        submitted.append(payload)
        raise OSError(f"deliberate feedback failure {failure_secret}")

    controller = FeedbackController(log_path=diagnostic_path, submitter=fail_submit, logger=logger)
    contact_prefix = "qq:123456 " + "x" * 170 + " "
    try:
        assert controller.submit(category="bug", content=f"问题仍可复现 {secret}", contact=contact_prefix + secret)
        qtbot.waitUntil(lambda: not controller.snapshot.submitting)
        payload, = submitted
        assert payload["content"].startswith("问题仍可复现 ")
        assert payload["contact"].startswith(contact_prefix)
        assert len(payload["contact"]) <= 200
        assert payload["extra_info"].startswith("existing log ")
        assert "contact-canary" not in json.dumps(payload)
        assert "deliberate feedback failure" in controller.snapshot.last_error
        assert failure_secret not in controller.snapshot.last_error
        assert "deliberate feedback failure" in failure_log.getvalue()
        assert failure_secret not in failure_log.getvalue()
        data = (log_dir / LOG_FILENAME).read_bytes()
        assert b"deliberate feedback failure" in data
        assert failure_secret.encode() not in data
    finally:
        controller.shutdown()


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


def test_hub_updates_and_feedback_end_to_end(qapp, qtbot, local_backend, tmp_path: Path, diagnostic_registry):
    base_url, server_app = local_backend
    _publish_test_release(
        server_app.releases, base_url, "3.0.0", "DesktopCompanion-Setup-3.0.0.exe",
        b"MZ-installer-v3.0.0", {"DesktopCompanion.exe": b"app-v3.0.0"},
    )
    snapshot = PetRegistry(resource_root() / "pets", None, validator=AnimationCatalog.load_definition).refresh()

    launched: list[Path] = []
    updater = UpdateController(
        server_url=base_url,
        current_version="3.0.0",
        updates_dir=tmp_path / "updates",
        installer_launcher=launched.append,
        public_keys=_TEST_RELEASE_KEYS,
        require_signature=True,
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
        _publish_test_release(
            server_app.releases, base_url, "3.1.0", "DesktopCompanion-Setup-3.1.0.exe",
            installer_bytes, {"DesktopCompanion.exe": b"app-v3.1.0"},
            notes="- 自动更新测试版本\n- 修复已知问题",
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

        contact_secret = "hub-contact-canary-T3G71zRc /?"
        register_secret(contact_secret)
        contact_padding = " " + "x" * 170 + " "
        contact_prefix = "qq:123456" + contact_padding
        assert len(contact_prefix) < 200 < len(contact_prefix + contact_secret)
        contact_edit.end(False)
        contact_edit.insert(contact_padding + contact_secret)
        assert contact_edit.text() == contact_prefix + contact_secret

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
        assert rows[0]["contact"].startswith(contact_prefix)
        assert len(rows[0]["contact"]) <= 200
        assert "hub-contact-canary" not in rows[0]["contact"]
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


def _inventory(entries: dict[str, bytes]) -> list[dict]:
    return [
        {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for path, data in entries.items()
    ]


def _signed_test_release(
    version: str, filename: str, installer: bytes, inventory: dict, *, notes: str = "", download_url: str = "",
) -> dict:
    inventory_bytes = json.dumps(inventory, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return sign_release_manifest({
        "version": version,
        "min_supported_version": "3.0.0",
        "mandatory": False,
        "filename": filename,
        "size_bytes": len(installer),
        "sha256": hashlib.sha256(installer).hexdigest(),
        "files_manifest_sha256": hashlib.sha256(inventory_bytes).hexdigest(),
        "notes": notes,
        "download_url": download_url,
    }, _TEST_RELEASE_SEED.hex(), key_id="test")


def _publish_test_release(
    releases: ReleaseStore, base_url: str, version: str, filename: str, installer: bytes,
    contents: dict[str, bytes], *, notes: str = "",
) -> dict:
    files = _inventory(contents)
    for entry in files:
        data = contents[entry["path"]]
        releases.save_object(entry["sha256"], io.BytesIO(data), len(data), 1024)
    inventory = releases.save_files({"version": version, "files": files})
    (releases.releases_dir / filename).write_bytes(installer)
    manifest = _signed_test_release(version, filename, installer, inventory, notes=notes)
    return releases.save_metadata(manifest, base_url)


def _install(root: Path, entries: dict[str, bytes]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for path, payload in entries.items():
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(payload)
    return root


def _record_managed(root: Path, paths) -> None:
    (root / ".installed-manifest.json").write_text(
        json.dumps({"files": list(paths)}, ensure_ascii=False), encoding="utf-8",
    )


def test_delta_plan_reuses_local_content_and_protects_uninstaller(tmp_path):
    install = _install(tmp_path / "install", {
        "DesktopCompanion.exe": b"exe", "_internal/new.pyc": b"bad",
        "_internal/renamed.dll": b"shared", "_internal/old/deep.dat": b"gone",
        "_internal/user-note.txt": b"user file",
        "unins000.exe": b"uninstaller", "UNINS000.DAT": b"records", "unins000.msg": b"messages",
    })
    _record_managed(install, (
        "DesktopCompanion.exe", "_internal/new.pyc", "_internal/renamed.dll",
        "_internal/old/deep.dat", "_internal/missing.dat",
    ))
    files = _inventory({
        "DesktopCompanion.exe": b"exe", "_internal/new.pyc": b"new",
        "_internal/copied.pyc": b"new", "_internal/shared.dll": b"shared",
    })
    plan = compute_delta_plan(install, files)
    assert {entry["path"] for entry in plan.changed_files} == {
        "_internal/new.pyc", "_internal/copied.pyc", "_internal/shared.dll",
    }
    assert plan.deleted_paths == ("_internal/old/deep.dat", "_internal/renamed.dll")
    assert set(plan.local_sources.values()) == {install / "_internal/renamed.dll"}
    assert plan.download_bytes == len(b"new")
    assert plan.full_bytes == sum(entry["size"] for entry in files)


def test_legacy_install_without_managed_manifest_has_no_deletions(tmp_path):
    install = _install(tmp_path / "install", {
        "DesktopCompanion.exe": b"exe", "_internal/old.dll": b"old", "user.txt": b"user file",
    })
    plan = compute_delta_plan(install, _inventory({"DesktopCompanion.exe": b"updated"}))
    assert plan.deleted_paths == ()


@pytest.mark.parametrize("path", [
    "../outside", "C:/outside", "/outside", "_internal\\app.pyc",
    "unins000.exe", "file:stream", ".installed-manifest.json",
])
def test_delta_plan_rejects_unsafe_release_paths(tmp_path, path):
    install = _install(tmp_path / "install", {"DesktopCompanion.exe": b"exe"})
    with pytest.raises(ValueError):
        compute_delta_plan(install, _inventory({path: b"new"}))


def test_delta_plan_rejects_linked_install_file(tmp_path):
    install = _install(tmp_path / "install", {"DesktopCompanion.exe": b"exe"})
    outside = tmp_path / "other"
    outside.write_bytes(b"keep")
    try:
        (install / "linked").symlink_to(outside)
    except (NotImplementedError, OSError):
        if sys.platform != "win32":
            raise
        outside.unlink()
        outside.mkdir()
        subprocess.run(
            [os.environ["ComSpec"], "/d", "/c", "mklink", "/J", str(install / "linked"), str(outside)],
            capture_output=True, check=True,
        )
    with pytest.raises(ValueError, match="链接"):
        compute_delta_plan(install, _inventory({"DesktopCompanion.exe": b"exe"}))


@pytest.mark.parametrize("wrong_bytes", [b"oversized", b"bad"], ids=["wrong-size", "wrong-sha256"])
def test_delta_download_rejects_bad_cas_object_and_cleans_stage(tmp_path, wrong_bytes):
    install = _install(tmp_path / "install", {"DesktopCompanion.exe": b"old"})
    files = _inventory({"DesktopCompanion.exe": b"new"})
    stage = tmp_path / "updates" / "delta-invalid"
    plan = compute_delta_plan(install, files, target_version="3.3.0", staging_dir=stage)
    release = ReleaseManifest(version="3.3.0", cas_objects_url_template="http://localhost/api/v1/update/objects/{sha256}")

    def opener(request, *, timeout):
        assert request.full_url.endswith("/api/v1/update/objects/" + files[0]["sha256"])
        assert request.get_method() == "GET"
        return io.BytesIO(wrong_bytes)

    with pytest.raises(ValueError, match="SHA-256|大小"):
        download_delta_update(release, plan, opener=opener)
    assert not list(stage.parent.iterdir())
    assert (install / "DesktopCompanion.exe").read_bytes() == b"old"


def test_delta_cancel_removes_cas_stage(tmp_path):
    install = _install(tmp_path / "install", {"DesktopCompanion.exe": b"old"})
    files = _inventory({"DesktopCompanion.exe": b"new"})
    stage = tmp_path / "updates" / "delta-cancelled"
    plan = compute_delta_plan(install, files, target_version="3.3.0", staging_dir=stage)
    release = ReleaseManifest(version="3.3.0", cas_objects_url_template="http://localhost/api/v1/update/objects/{sha256}")
    cancel = threading.Event()

    def opener(request, *, timeout):
        return io.BytesIO(b"new")

    with pytest.raises(DownloadCancelledError):
        download_delta_update(
            release, plan, opener=opener, cancel_event=cancel, progress_cb=lambda *_: cancel.set(),
        )
    assert not list(stage.parent.iterdir())


def test_cleanup_update_artifacts_preserves_settings_pets_and_installed_hd_packs(tmp_path):
    updates = _install(tmp_path / "Local/DesktopCompanion/updates", {
        "setup.exe": b"installer", "interrupted.part": b"partial", "scratch.tmp": b"",
        "patch.ZIP": b"zip", "delta-abandoned/payload/nested/old": b"old", "note.txt": b"keep",
    })
    roaming = _install(tmp_path / "Roaming/DesktopCompanion", {
        "settings.ini": b"settings", "pets/custom/pet.json": b"pet",
        "hd-packs/shiyi/pet.json": b"installed", "hd-packs/shiyi/atlas.webp": b"atlas",
        "hd-packs/.tmp/stage_shiyi/old": b"temporary", "hd-packs/ziling.staging-123/a": b"temporary",
        "hd-packs/partial.tmp/a": b"temporary", "hd-packs/names.staging/pet.json": b"installed",
    })
    cleanup_update_artifacts(updates, hd_packs_dir=roaming / "hd-packs")
    assert sorted(p.name for p in updates.iterdir()) == ["note.txt"]
    assert sorted(p.name for p in (roaming / "hd-packs").iterdir()) == ["names.staging", "shiyi"]
    assert (roaming / "settings.ini").read_bytes() == b"settings"
    assert (roaming / "pets/custom/pet.json").read_bytes() == b"pet"
    assert (roaming / "hd-packs/shiyi/atlas.webp").read_bytes() == b"atlas"


def test_cleanup_retries_installer_still_locked_on_startup(qtbot, tmp_path, exclusive_read_lock):
    setup = tmp_path / "setup.exe"
    setup.write_bytes(b"old package")
    with exclusive_read_lock(setup):
        cleanup_update_artifacts(tmp_path)
        assert setup.exists()
    qtbot.waitUntil(lambda: not setup.exists(), timeout=5000)


@pytest.mark.parametrize("stale", [False, True], ids=["cas", "404-fallback"])
def test_delta_update_hub_and_controller(qapp, qtbot, local_backend, tmp_path, monkeypatch, stale):
    base, server = local_backend
    old = {"DesktopCompanion.exe": b"exe", "_internal/old.pyc": b"old", "_internal/readme.dat": b"obsolete"}
    install = _install(tmp_path / "安装目录", old)
    _record_managed(install, old)
    releases = server.releases

    full = b"MZ" + b"full installer" * 1024
    remote = {"DesktopCompanion.exe": b"exe", "_internal/新.pyc": b"new"}
    published = _publish_test_release(releases, base, "3.3.0", "install.exe", full, remote)
    assert published["delta_available"] is False and published["cas_objects_available"] is True
    with pytest.raises(HTTPError) as retired:
        urllib.request.urlopen(urllib.request.Request(base + "/api/v1/update/delta", method="POST"), timeout=5)
    assert retired.value.code == 410
    retired.value.close()

    updater = UpdateController(
        server_url=base, current_version="3.2.0", install_dir=install, updates_dir=tmp_path / "updates",
        public_keys=_TEST_RELEASE_KEYS, require_signature=True,
    )
    registry = PetRegistry(resource_root() / "pets", None, validator=AnimationCatalog.load_definition).refresh()
    controller, *_ = _controller(qapp, settings=AppSettings(pet_id="shiyi"), pet_registry=_PublishedRegistry(registry))
    controller.updater.shutdown()
    controller.updater = updater
    try:
        hub = controller.ui.open_hub("updates_feedback")
        page = hub.page
        qtbot.mouseClick(page.findChild(QAbstractButton, "checkUpdateButton"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: updater.snapshot.phase == "available", timeout=5000)
        assert updater.snapshot.update_mode == "delta"
        assert updater.snapshot.delta_download_bytes == len(b"new")
        assert updater.snapshot.delta_changed_count == 1
        assert updater.snapshot.delta_deleted_count == 2
        assert "增量更新" in page.findChild(QLabel, "updateDownloadDetails").text()

        if stale:
            releases.save_metadata({"version": "3.4.0"}, base)
            assert (releases.releases_dir / "install.exe").exists()
            full = b"MZ-new-installer"
            _publish_test_release(releases, base, "3.5.0", "new-install.exe", full, {"DesktopCompanion.exe": b"replacement"})
            assert not (releases.releases_dir / "install.exe").exists()
        qtbot.mouseClick(page.findChild(QAbstractButton, "downloadUpdateButton"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: updater.snapshot.phase == "ready", timeout=5000)
        button = page.findChild(QAbstractButton, "installUpdateButton")
        path = updater.snapshot.downloaded_path
        if stale:
            assert updater.snapshot.update_mode == "full"
            assert updater.snapshot.release.version == "3.5.0"
            assert path.read_bytes() == full
            assert button.text() == "立即安装更新"
            assert not list(updater.updates_dir.glob("delta-*"))
        else:
            assert updater.snapshot.update_mode == "delta"
            assert not list(path.glob("*.zip"))
            assert (path / "payload/_internal/新.pyc").read_bytes() == b"new"
            assert button.text() == "立即应用增量更新并重启"
            calls = []
            monkeypatch.setattr(
                "shiyi_desktop_pet.update_service.launch_delta_apply_helper",
                lambda stage, **kwargs: calls.append((stage, kwargs)),
            )
            with qtbot.waitSignal(updater.deltaApplyStarted, timeout=1000):
                qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
            assert calls == [(path, {"current_pid": os.getpid(), "relaunch_exe": install / "DesktopCompanion.exe"})]
    finally:
        controller.shutdown()
        controller.window.close()


@pytest.fixture
def windows_probe_exe(tmp_path):
    if sys.platform != "win32":
        pytest.skip("requires Windows PowerShell")
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    probe_path = tmp_path / "probe.exe"
    script = """
$code = @'
using System;
using System.IO;
public static class UpdateProbe {
    public static void Main() {
        File.WriteAllText(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "started.marker"), "ran");
    }
}
'@
Add-Type -TypeDefinition $code -OutputAssembly $env:DELTA_PROBE_OUTPUT -OutputType WindowsApplication
"""
    subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script], check=True,
        env={**os.environ, "DELTA_PROBE_OUTPUT": str(probe_path)},
        capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return probe_path.read_bytes()


@pytest.mark.parametrize("valid", [True, False], ids=["launch-and-clean", "reject-then-clean"])
def test_real_powershell_full_installer_removes_itself(qtbot, tmp_path, windows_probe_exe, valid):
    updates = _install(tmp_path / "下载目录", {"setup.exe": windows_probe_exe})
    setup = updates / "setup.exe"
    digest = hashlib.sha256(windows_probe_exe).hexdigest() if valid else "0" * 64
    script = launch_installer(setup, sha256=digest)
    qtbot.waitUntil(lambda: not script.exists() and not setup.exists(), timeout=15000)
    assert (updates / "started.marker").exists() is valid


@pytest.mark.parametrize("outcome", ["success", "unmanaged-deletion", "backup-failure", "rollback", "timeout"])
def test_real_powershell_delta_apply_self_cleanup(qtbot, tmp_path, exclusive_read_lock, outcome):
    install = _install(tmp_path / "桌面灵伴 '安装'", {
        "DesktopCompanion.exe": b"old app", "_internal/旧/obsolete.dat": b"obsolete",
        "_internal/user.txt": b"user data",
        "unins000.exe": b"uninstaller", "unins000.dat": b"uninstall log", "unins000.msg": b"uninstall messages",
    })
    old_managed = ["DesktopCompanion.exe", "_internal/旧/obsolete.dat"]
    _record_managed(install, old_managed)
    stage = tmp_path / "下载目录" / f"delta-{outcome}"
    updates = {"DesktopCompanion.exe": b"new app", "_internal/新增/resource.dat": b"new"}
    _install(stage / "payload", updates)
    deleted_paths = ["_internal/旧/obsolete.dat"]
    if outcome == "unmanaged-deletion":
        deleted_paths.append("_internal/user.txt")
    (stage / "apply_plan.json").write_text(json.dumps({
        "version": "3.3.0", "install_dir": str(install), "exe_path": str(install / "DesktopCompanion.exe"),
        "changed_files": _inventory(updates), "deleted_paths": deleted_paths, "managed_paths": list(updates),
    }, ensure_ascii=False), encoding="utf-8")
    old = install / "_internal/旧/obsolete.dat"
    child = subprocess.Popen([sys._base_executable, "-c", "import time; time.sleep(60)"])
    try:
        script = launch_delta_apply_helper(stage, current_pid=child.pid, wait_timeout_sec=1 if outcome == "timeout" else 15)
        assert script.read_bytes().startswith(b"\xef\xbb\xbf")
        assert (install / "DesktopCompanion.exe").read_bytes() == b"old app"

        def finish():
            child.terminate()
            child.wait(timeout=5)
            qtbot.waitUntil(lambda: not script.exists() and not stage.exists(), timeout=15000)

        if outcome == "timeout":
            qtbot.waitUntil(lambda: not script.exists() and not stage.exists(), timeout=15000)
        elif outcome == "backup-failure":
            with exclusive_read_lock(old):
                finish()
        elif outcome == "rollback":
            # Python's Windows file handle permits reading the backup and denies deletion.
            with old.open("rb"):
                finish()
        else:
            finish()
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)

    if outcome == "success":
        assert (install / "DesktopCompanion.exe").read_bytes() == b"new app"
        assert (install / "_internal/新增/resource.dat").read_bytes() == b"new"
        assert not old.parent.exists()
    else:
        assert (install / "DesktopCompanion.exe").read_bytes() == b"old app"
        assert not (install / "_internal/新增").exists()
        assert old.read_bytes() == b"obsolete"
    assert (install / "unins000.exe").read_bytes() == b"uninstaller"
    assert (install / "unins000.dat").read_bytes() == b"uninstall log"
    assert (install / "unins000.msg").read_bytes() == b"uninstall messages"
    assert (install / "_internal/user.txt").read_bytes() == b"user data"
    manifest = json.loads((install / ".installed-manifest.json").read_text(encoding="utf-8"))
    assert manifest["files"] == (list(updates) if outcome == "success" else old_managed)


def test_real_powershell_relaunches_new_executable(qtbot, tmp_path, windows_probe_exe):
    install = _install(tmp_path / "安装目录", {"DesktopCompanion.exe": b"old app"})
    stage = tmp_path / "delta-restart"
    updates = {"DesktopCompanion.exe": windows_probe_exe}
    _install(stage / "payload", updates)
    exe = install / "DesktopCompanion.exe"
    (stage / "apply_plan.json").write_text(json.dumps({
        "version": "3.3.0", "install_dir": str(install), "exe_path": str(exe),
        "changed_files": _inventory(updates), "deleted_paths": [], "managed_paths": list(updates),
    }, ensure_ascii=False), encoding="utf-8")
    child = subprocess.Popen([sys._base_executable, "-c", "pass"])
    child.wait(timeout=5)
    script = launch_delta_apply_helper(stage, current_pid=child.pid, relaunch_exe=exe)
    marker = install / "started.marker"
    qtbot.waitUntil(lambda: marker.is_file() and not stage.exists() and not script.exists(), timeout=15000)
    assert exe.read_bytes() == windows_probe_exe

def test_cached_installer_digest_is_checked_on_worker(qapp, qtbot, tmp_path, monkeypatch):
    from shiyi_desktop_pet import update_service as updates

    payload = b"cached test installer"
    candidate = tmp_path / "cached.exe"
    candidate.write_bytes(payload)
    version = "99.0.0"
    inventory = {"version": version, "total_bytes": len(payload), "files": _inventory({"DesktopCompanion.exe": payload})}
    manifest = ReleaseManifest.from_dict(_signed_test_release(
        version, candidate.name, payload, inventory, download_url="https://example.org/cached.exe",
    ))
    worker_threads = []
    original = updates._hash_file

    def record(path):
        worker_threads.append(threading.get_ident())
        return original(path)

    monkeypatch.setattr(updates, "_hash_file", record)
    controller = UpdateController(
        current_version="3.0.0", updates_dir=tmp_path, manifest_fetcher=lambda _: manifest,
        public_keys=_TEST_RELEASE_KEYS, require_signature=True,
    )
    try:
        assert controller.check_for_updates()
        qtbot.waitUntil(lambda: controller.snapshot.phase == "ready")
        assert worker_threads and threading.get_ident() not in worker_threads
    finally:
        controller.shutdown()
