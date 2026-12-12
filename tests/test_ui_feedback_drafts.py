from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from threading import Event
import weakref

import pytest

from shiyi_desktop_pet import feedback_service
from shiyi_desktop_pet.diagnostic_redaction import registered_secrets_snapshot
from shiyi_desktop_pet.feedback_service import MAX_FEEDBACK_CHARS
from test_ai_ui import app
from test_ui_surfaces import collect_qt, library, make_app


@pytest.mark.parametrize(("value", "expected"), [
    (None, None), ("", None), ("²", None), ("９", None), ("9" * 5000, None),
    (True, None), (3.5, None), ([], None), (0, None), (-1, None),
    (2147483648, None), ("2147483648", None), (2147483647, 2147483647), ("42", 42), (9, 9),
], ids=["null", "empty", "superscript", "fullwidth", "too-long", "bool", "float", "list", "zero",
        "negative", "overflow", "string-overflow", "max", "decimal", "integer"])
def test_ui_fix_feedback_id_is_optional_and_fits_qt_integer(qapp, qtbot, value, expected):
    controller = feedback_service.FeedbackController(submitter=lambda *_: {"ok": True, "id": value})
    tickets = []
    controller.submitted.connect(tickets.append)
    try:
        assert controller.submit(category="bug", content="测试编号", include_diagnostics=False)
        qtbot.waitUntil(lambda: not controller.snapshot.submitting)
        result = controller.snapshot
        assert result.last_ticket_id == expected and not result.last_error
        assert "已收到" in result.last_message
        assert ("反馈编号" in result.last_message) == (expected is not None)
        assert tickets == ([] if expected is None else [expected])
    finally:
        controller.shutdown()


def test_ui_fix_bad_feedback_id_keeps_production_event_loop_alive():
    # Run the actual global hook in a child so a regression cannot quit pytest.
    program = """
import logging
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from shiyi_desktop_pet.feedback_service import FeedbackController
from shiyi_desktop_pet.logging_setup import install_exception_hook

app = QApplication([])
install_exception_hook(logging.getLogger('feedback-test'), hook_supplier=lambda: None, tray_supplier=lambda: None)
controller = FeedbackController(submitter=lambda *_: {'ok': True, 'id': '²'})
def changed():
    if not controller.snapshot.submitting:
        QTimer.singleShot(30, lambda: app.exit(17))
controller.stateChanged.connect(changed)
QTimer.singleShot(4000, lambda: app.exit(99))
assert controller.submit(category='bug', content='sample', include_diagnostics=False)
assert app.exec() == 17
assert not controller.snapshot.submitting and controller.snapshot.last_ticket_id is None
assert controller.snapshot.last_message and not controller.snapshot.last_error
"""
    result = subprocess.run([sys.executable, "-c", program], cwd=Path(feedback_service.__file__).parents[1],
                            capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_ui_r13_feedback_draft_survives_page_changes_and_failed_submission(make_app, qtbot, monkeypatch):
    app = make_app()
    feedback = app.feedback_client
    let_finish = Event()
    payloads = []

    def fail(_url, payload):
        payloads.append(payload)
        let_finish.wait(timeout=5)
        raise OSError("模拟反馈网络故障")

    monkeypatch.setattr(feedback, "_submitter", fail)
    hub = app.ui.open_hub("updates_feedback")
    hub.page.content_edit.setPlainText("本次反馈草稿")
    hub.page.contact_edit.setText("example@example.com")
    hub.page.category_picker.buttons[1].click()
    hub.page.diag_switch.click()
    hub.show_page("gallery")
    hub.show_page("updates_feedback")
    page = hub.page
    assert page.content_edit.toPlainText() == "本次反馈草稿"
    assert page.contact_edit.text() == "example@example.com"
    assert page.char_count.text() == f"6 / {MAX_FEEDBACK_CHARS}"
    assert page.category_picker.buttons[1].isChecked()
    assert not page.diag_switch.isChecked()

    try:
        page.submit_btn.click()
        assert feedback.snapshot.submitting
        assert all(not widget.isEnabled() for widget in (
            page.content_edit, page.contact_edit, page.diag_switch, page.submit_btn,
            *page.category_picker.buttons,
        ))
        page.category_picker.buttons[0].click()
        page.diag_switch.click()
        assert hub.feedback_category == "feature" and not hub.feedback_include_diagnostics
        hub.show_page("gallery")
        let_finish.set()
        qtbot.waitUntil(lambda: not feedback.snapshot.submitting)
    finally:
        let_finish.set()

    hub.show_page("updates_feedback")
    assert payloads[0]["category"] == "feature"
    assert payloads[0]["os_info"] == ""
    assert payloads[0]["pet_id"] == ""
    assert "模拟反馈网络故障" in hub.page.feedback_status.text()
    assert hub.page.content_edit.toPlainText() == "本次反馈草稿"
    assert hub.page.contact_edit.text() == "example@example.com"
    assert hub.page.category_picker.buttons[1].isChecked()
    assert not hub.page.diag_switch.isChecked()
    assert hub.page.content_edit.isEnabled() and hub.page.submit_btn.isEnabled()


@pytest.mark.parametrize(("operation", "known_at_edit"), [
    ("delete", True), ("replace", True), ("delete", False),
])
def test_ui_review_p1_02_feedback_json_excludes_retired_credentials(app, qtbot, monkeypatch, operation, known_at_edit):
    controller, _, _ = app
    controller.save_ai_settings(ai_enabled=True, ai_provider_id="custom",
                                ai_base_url="http://localhost:11434/v1", ai_model="fixture")
    canary = "fixture-feedback-retired-key"
    sent = []

    def capture_request(request, **_kwargs):
        sent.append(json.loads(request.data))
        return BytesIO(b'{"ok":true,"id":42}')

    monkeypatch.setattr(feedback_service, "open_http", capture_request)
    hub = controller.ui.open_hub("chat")
    if known_at_edit:
        hub.page.key.setText(canary)
        hub.page._save_key()
        assert canary in registered_secrets_snapshot()
    hub.show_page("updates_feedback")
    hub.page.content_edit.setPlainText(f"复现步骤含凭据 {canary}")
    contact_prefix = "x" * 195
    hub.page.contact_edit.setText(f"{contact_prefix} {canary}")
    hub.page.diag_switch.click()
    cached_safely = all(canary not in value for value in (hub.feedback_content, hub.feedback_contact))
    assert cached_safely is known_at_edit
    hub.show_page("chat")
    if not known_at_edit:
        hub.page.key.setText(canary)
        hub.page._save_key()
        assert canary in registered_secrets_snapshot()
    if operation == "delete":
        hub.page._clear_key()
    else:
        hub.page.key.setText("fixture-feedback-next-account")
        hub.page._save_key()
    assert canary not in registered_secrets_snapshot()

    hub.show_page("updates_feedback")
    hub.page.submit_btn.click()
    qtbot.waitUntil(lambda: controller.feedback_client.snapshot.last_ticket_id == 42)
    assert len(sent) == 1
    assert sent[0]["content"] == "复现步骤含凭据 [REDACTED_SECRET]"
    assert sent[0]["contact"] == contact_prefix + " [RED"
    assert not sent[0]["extra_info"] and not sent[0]["os_info"] and not sent[0]["pet_id"]


@pytest.mark.parametrize("ticket_id", [None, 42])
def test_ui_r14_feedback_success_clears_only_the_submitted_body(make_app, qtbot, monkeypatch, ticket_id):
    app = make_app()
    feedback = app.feedback_client
    let_finish = Event()

    def succeed(_url, _payload):
        let_finish.wait(timeout=5)
        return {} if ticket_id is None else {"id": ticket_id}

    monkeypatch.setattr(feedback, "_submitter", succeed)
    hub = app.ui.open_hub("updates_feedback")
    hub.page.content_edit.setPlainText("请保留我的联系方式")
    hub.page.contact_edit.setText("my-contact")
    try:
        hub.page.submit_btn.click()
        assert feedback.snapshot.submitting
        hub.show_page("gallery")
        let_finish.set()
        qtbot.waitUntil(lambda: not feedback.snapshot.submitting)
    finally:
        let_finish.set()

    hub.show_page("updates_feedback")
    assert feedback.snapshot.last_ticket_id == ticket_id
    if ticket_id is not None:
        assert f"#{ticket_id}" in hub.page.feedback_status.text()
    assert hub.page.content_edit.toPlainText() == ""
    assert hub.page.contact_edit.text() == "my-contact"

    hub.page.content_edit.setPlainText("旧结果不应影响这份新草稿")
    hub.show_page("gallery")
    hub.show_page("updates_feedback")
    assert hub.page.content_edit.toPlainText() == "旧结果不应影响这份新草稿"


def test_ui_fix_feedback_counter_limit_applies_before_credential_masking(app, monkeypatch):
    controller, _, _ = app
    page = controller.ui.open_hub("updates_feedback").page
    canary = "private-feedback-candidate"
    controller.secret_store.set_secret("custom", canary, origin="https://example.invalid")
    text = "字" * (MAX_FEEDBACK_CHARS - len(canary) + 1) + canary
    page.content_edit.setPlainText(text)
    assert len(page.hub.feedback_content) < MAX_FEEDBACK_CHARS
    monkeypatch.setattr(controller.feedback_client, "submit", lambda **_: pytest.fail("oversized feedback"))
    page.submit_btn.click()
    assert "不能超过" in page.feedback_status.text() and page.content_edit.toPlainText() == text


def test_ui_r14_feedback_keeps_a_newer_revision_and_rejected_input(make_app, qtbot, monkeypatch):
    app = make_app()
    feedback = app.feedback_client
    hub = app.ui.open_hub("updates_feedback")
    page = hub.page
    payloads = []

    def succeed(_url, payload):
        payloads.append(payload)
        return {}

    monkeypatch.setattr(feedback, "_submitter", succeed)
    too_long = "字" * (MAX_FEEDBACK_CHARS + 1)
    page.content_edit.setPlainText(too_long)
    page.submit_btn.click()
    assert not feedback.snapshot.submitting and hub.feedback_pending is None
    assert page.content_edit.toPlainText() == too_long

    page.content_edit.setPlainText("刚提交的反馈")
    page.submit_btn.click()
    assert feedback.snapshot.submitting
    page.content_edit.setPlainText("提交后写入的新草稿")
    qtbot.waitUntil(lambda: not feedback.snapshot.submitting)
    assert [payload["content"] for payload in payloads] == ["刚提交的反馈"]
    assert page.content_edit.toPlainText() == "提交后写入的新草稿"


def test_ui_r14_pending_feedback_releases_closed_hub_and_does_not_clear_reopened_draft(
    make_app, qtbot, qapp, monkeypatch,
):
    app = make_app()
    feedback = app.feedback_client
    let_finish = Event()

    def succeed(_url, _payload):
        let_finish.wait(timeout=5)
        return {"id": 42}

    monkeypatch.setattr(feedback, "_submitter", succeed)
    hub = app.ui.open_hub("updates_feedback")
    old_hub, old_page = weakref.ref(hub), weakref.ref(hub.page)
    hub.page.content_edit.setPlainText("来自已经关闭的主控台")
    try:
        hub.page.submit_btn.click()
        assert feedback.snapshot.submitting
        hub.close()
        del hub
        collect_qt(qapp)
        assert old_hub() is None and old_page() is None

        new_hub = app.ui.open_hub("updates_feedback")
        assert new_hub.page.content_edit.toPlainText() == ""
        new_hub.page.content_edit.setPlainText("新主控台的草稿")
        let_finish.set()
        qtbot.waitUntil(lambda: not feedback.snapshot.submitting)
        assert new_hub.page.content_edit.toPlainText() == "新主控台的草稿"
    finally:
        let_finish.set()
