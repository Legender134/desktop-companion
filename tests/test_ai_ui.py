from threading import Event

import pytest
from PySide6.QtCore import QPoint, QRect, QRectF, Qt
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtWidgets import QLineEdit, QWidget

from app_support import FakeHook, FakeStartup, FakeTray, MemorySettingsStore
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.llm_provider import CompletionFinish, LLMProviderError, TextDelta
from shiyi_desktop_pet.persona import parse_persona
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.secret_store import SessionSecretStore
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.speech_bubble import SpeechBubbleWindow
from shiyi_desktop_pet.ui.chat_input import ChatMessageEdit


@pytest.fixture
def app(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    requests = []
    release = Event()

    class Provider:
        def stream(self, request, cancel):
            requests.append(request)
            yield TextDelta("在呢，<b>你好</b>。")
            while not release.wait(0.01):
                if cancel.is_set():
                    return
            yield TextDelta("今天过得怎样？")
            yield CompletionFinish()

    controller = DesktopPetApplication(
        qapp, settings_store=MemorySettingsStore(AppSettings()), startup_manager=FakeStartup(),
        hook_factory=FakeHook, tray_factory=FakeTray, secret_store=SessionSecretStore(),
        pet_registry=PetRegistry(resource_root() / "pets", None), auto_check_updates=False,
        ai_provider_factory=lambda _provider, _base: Provider(),
    )
    try:
        yield controller, requests, release
    finally:
        release.set()
        controller.shutdown()


def test_message_enter_and_escape_do_not_interrupt_ime_preedit(qapp, qtbot):
    edit = ChatMessageEdit()
    qtbot.addWidget(edit)
    edit.show()
    sends = []
    escapes = []
    edit.sendRequested.connect(lambda: sends.append(edit.text()))
    edit.escapeRequested.connect(lambda: escapes.append(True))

    qapp.sendEvent(edit, QInputMethodEvent("nihao", []))
    qtbot.keyClick(edit, Qt.Key.Key_Return)
    qtbot.keyClick(edit, Qt.Key.Key_Escape)
    assert not sends and not escapes

    commit = QInputMethodEvent()
    commit.setCommitString("你好")
    qapp.sendEvent(edit, commit)
    qtbot.keyClick(edit, Qt.Key.Key_Enter)
    qtbot.keyClick(edit, Qt.Key.Key_Escape)
    assert sends == ["你好"] and escapes == [True]


def test_chat_opt_in_discloses_destination_and_keeps_key_out_of_settings(app):
    controller, requests, _ = app
    page = controller.ui.open_hub("chat").page
    assert not page.enabled.isChecked()
    assert not page.message.isEnabled()
    assert not requests
    assert page.key.echoMode() == QLineEdit.EchoMode.Password
    assert "仅本次会话" in page.key_status.text()

    page.provider.setCurrentIndex(page.provider.findData("ollama"))
    page.provider.activated.emit(page.provider.currentIndex())
    assert page.base_url.text() == "http://localhost:11434/v1"
    assert page.model.text() == ""
    assert "localhost:11434/v1/chat/completions" in page.draft_destination.text()

    key = "unit-credential-canary"
    page.model.setText(key)
    page.key.setText(key)
    page.enabled.setChecked(True)
    page._save_config()
    page._save_key()
    assert not controller.settings.ai_enabled
    assert not controller.secret_store.list_keys()
    assert key not in page.draft_destination.text()

    page.model.setText("qwen-test")
    page.base_url.setText("https://UNIT-CREDENTIAL-CANARY/v1")
    page._save_config()
    assert not controller.settings.ai_enabled

    page.base_url.setText("https://user:password@provider.example/v1")
    page._save_key()
    assert not controller.secret_store.list_keys()

    page.base_url.setText("http://localhost:11434/v1")
    page._save_config()
    page._save_key()
    assert controller.settings.ai_enabled and page.message.isEnabled()
    assert page.key.text() == ""
    assert controller.secret_store.get_secret("ollama", origin="http://localhost:11434") == key
    assert controller.secret_store.get_secret("ollama", origin="http://localhost:1234") is None
    assert key not in repr(controller.settings)
    assert all(key not in repr(settings) for settings in controller.settings_store.saved)
    assert "已绑定" in page.key_status.text()

    page.key.setText("new key 有空格")
    page._save_key()
    assert controller.secret_store.get_secret("ollama", origin="http://localhost:11434") == key
    assert "ASCII" in page.provider_status.text()

    page._clear_key()
    assert not controller.secret_store.list_keys()
    assert "未配置密钥" in page.key_status.text()


def test_chat_key_cannot_duplicate_persisted_persona(app):
    controller, _, _ = app
    canary = "unit-persona-credential-canary"
    controller.save_ai_persona("shiyi", parse_persona({"name": "十一", "background": canary}))
    page = controller.ui.open_hub("chat").page
    page.key.setText(canary)
    page._save_key()
    assert not controller.secret_store.list_keys()
    assert canary not in page.provider_status.text()


@pytest.mark.parametrize(("mapping", "message"), [
    ("run = running-right", "无法用于聊天"),
    ("waving = review", "别名与已有动作 ID 同名"),
])
def test_persona_mapping_errors_keep_the_draft_and_explain_why_saving_failed(app, mapping, message):
    controller, _, _ = app
    page = controller.ui.open_hub("chat").page
    saved = list(controller.settings_store.saved)
    editor = page.persona_fields["actionHints"]
    editor.setPlainText(mapping)
    page._save_persona()

    assert message in page.persona_status.text()
    assert editor.toPlainText() == mapping
    assert controller.settings_store.saved == saved


@pytest.mark.parametrize("operation", ["replace", "delete"])
def test_chat_key_change_rotates_scope_and_drops_all_prior_turns(app, qtbot, operation):
    controller, requests, release = app
    controller.save_ai_settings(ai_enabled=True, ai_provider_id="custom",
                                ai_base_url="http://localhost:11434/v1", ai_model="fixture")
    page = controller.ui.open_hub("chat").page
    page.key.setText("first-account-credential")
    page._save_key()
    release.set()
    service = controller.ai_conversation
    for index in range(8):
        assert service.submit("shiyi", f"first account turn {index}")
        qtbot.waitUntil(lambda: not service.snapshot("shiyi").busy)
    assert len(service.snapshot("shiyi").messages) == 16
    old_scope = service._current_session("shiyi").id
    if operation == "replace":
        page.key.setText("second-account-credential")
        page._save_key()
    else:
        page._clear_key()
    assert service.snapshot("shiyi").messages == ()
    assert service._current_session("shiyi").id != old_scope
    assert service.submit("shiyi", "fresh question")
    qtbot.waitUntil(lambda: not service.snapshot("shiyi").busy)
    assert [(m.role, m.content) for m in requests[-1].messages[1:]] == [("user", "fresh question")]


def test_hub_chat_works_with_zero_instances_and_marks_cancelled_reply(app, qtbot):
    controller, requests, release = app
    hub = controller.ui.open_hub("chat")
    page = hub.page
    controller.window.show()
    page.select_pet("songyu")
    page.persona_fields["style"].setPlainText("多说短句。")
    page._save_persona()
    assert controller.ai_persona("songyu").style == "多说短句。"
    assert controller.ai_persona("shiyi").style != "多说短句。"

    page.enabled.setChecked(True)
    page._save_config()
    page.message.setText("在吗？")
    qtbot.keyClick(page.message, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: "<b>你好</b>" in page.transcript.toPlainText())
    assert "在此页显示回复" in page.destination.text()
    assert controller.instances["main"].voice._bubble is None
    assert controller.close_instance("main", persist=False)
    assert not controller.instances and controller.ui.hub is hub
    assert hub.nav["chat"].isEnabled() and page.pet_id == "songyu"
    assert page.stop.isEnabled() and not page.send.isEnabled()
    page._stop()
    assert "未完成" in page.transcript.toPlainText()
    assert not page.stop.isEnabled() and page.send.isEnabled()

    page.message.setText("再聊一会儿")
    release.set()
    qtbot.keyClick(page.message, Qt.Key.Key_Enter)
    qtbot.waitUntil(lambda: "今天过得怎样？" in page.transcript.toPlainText() and not page.stop.isEnabled())
    assert any("多说短句。" in message.content for message in requests[-1].messages)
    assert all(message.content != "在吗？" for message in requests[-1].messages)
    assert "未完成" not in page.transcript.toPlainText()
    page.select_pet("shiyi")
    assert not page.transcript.toPlainText()
    page.select_pet("songyu")
    assert "再聊一会儿" in page.transcript.toPlainText()
    page._clear_history()
    assert not page.transcript.toPlainText()


def test_popover_chat_focus_blocks_digits_and_closes_when_pet_hides(app, qtbot):
    controller, _, _ = app
    controller.window.show()
    point = controller.window.body_global_rect().center().toPoint()
    controller.ui.open_popover("main", point)
    controller.ui.popover.findChild(QWidget, "chat").click()
    assert controller.ui.hub.page_key == "chat"
    page = controller.ui.hub.page
    page.enabled.setChecked(True)
    page._save_config()
    controller.ui.hub.close()

    controller.ui.open_popover("main", point)
    controller.ui.popover.findChild(QWidget, "chat").click()
    floating = controller.ui.chat_input
    assert floating is not None and floating.isVisible()
    qtbot.waitUntil(lambda: floating.edit.hasFocus() and controller.ui.focus_blocks_digits)
    assert controller.qapp.primaryScreen().availableGeometry().contains(floating.geometry())
    qtbot.keyClick(floating.edit, Qt.Key.Key_Escape)
    assert controller.ui.chat_input is None
    qtbot.waitUntil(lambda: not controller.ui.focus_blocks_digits)

    assert controller.ui.open_chat_input("main") is not None
    controller.window.hide()
    assert controller.ui.chat_input is None


def test_streaming_bubble_has_a_wrapped_tail_and_preserves_new_voice(qtbot):
    class Anchor(QWidget):
        def visible_body_global_rect(self):
            return QRectF(160, 240, 80, 100)

    pet = Anchor()
    qtbot.addWidget(pet)
    pet.show()
    bubble = SpeechBubbleWindow(pet)
    bubble.begin_stream()
    assert not bubble.isVisible()
    text = "首行\n" + ("这是一行很长的中文测试文字。" * 20) + "\n<b>结尾</b>"
    bubble.update_stream(text)
    assert bubble.isVisible()
    assert bubble.geometry().bottom() < 240
    assert bubble._preview_top > 0
    assert "首行" not in bubble.accessibleName()
    assert bubble.accessibleName().endswith("<b>结尾</b>")
    assert bubble.height() < 120

    bubble.end_stream(text, hold_ms=45)
    bubble.show_text("替换语音字幕")
    bubble.update_stream("迟到的回复")
    qtbot.wait(70)
    assert bubble.isVisible() and bubble.accessibleName() == "替换语音字幕"
    bubble.begin_stream()
    bubble.update_stream("新的回复")
    bubble.end_stream(hold_ms=20)
    qtbot.waitUntil(lambda: not bubble.isVisible())


def test_closed_pet_cannot_show_a_queued_reply_on_its_replacement(app, qtbot):
    controller, _, release = app
    pet = controller.primary_instance
    pet.window.show()
    page = controller.ui.open_hub("chat").page
    page.enabled.setChecked(True)
    page._save_config()
    page.message.setText("在吗？")
    qtbot.keyClick(page.message, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: "<b>你好</b>" in page.transcript.toPlainText())
    assert pet.voice._bubble.isVisible()

    # Allow the provider to finish while the GUI is occupied closing its target.
    release.set()
    assert controller.close_instance(pet.instance_id, persist=False)
    replacement = controller.add_instance_for_testing("main", pet_id="shiyi")
    qtbot.wait(100)
    snapshot = controller.ai_conversation.snapshot("shiyi")
    assert not snapshot.busy and not snapshot.messages
    assert snapshot.incomplete.reason == "cancelled"
    assert replacement.voice._bubble is None or not replacement.voice._bubble.isVisible()


def _open_quick_chat(controller):
    controller.save_ai_settings(ai_enabled=True, ai_provider_id="custom",
                                ai_base_url="http://localhost:11434/v1", ai_model="fixture")
    controller.window.show()
    return controller.ui.open_chat_input("main")


@pytest.mark.parametrize("history", ["typed", "cleared", "undone", "submitted"])
def test_ui_fix_account_switch_discards_quick_undo_and_redo(app, qtbot, history):
    controller, requests, release = app
    _open_quick_chat(controller)
    page = controller.ui.open_hub("chat").page
    page.key.setText("first-private-credential")
    page._save_key()
    floating = controller.ui.open_chat_input("main")
    edit = floating.edit
    edit.insert("旧账户的私密消息")
    if history == "cleared":
        edit.clear()
        assert edit.isUndoAvailable()
    elif history == "undone":
        edit.undo()
        assert edit.isRedoAvailable()
    elif history == "submitted":
        floating.send.click()
        qtbot.waitUntil(lambda: bool(requests))
    else:
        assert edit.isUndoAvailable()

    before = floating.draft()[0]
    page.key.setText("second-private-credential")
    page._save_key()
    assert floating.draft()[0] != before
    release.set()
    assert not edit.text() and not edit.isUndoAvailable() and not edit.isRedoAvailable()
    menu = edit.createStandardContextMenu()
    try:
        actions = {action.objectName(): action for action in menu.actions()}
        for name in ("edit-undo", "edit-redo"):
            assert not actions[name].isEnabled()
            actions[name].trigger()
    finally:
        menu.deleteLater()
    for key in (Qt.Key.Key_Z, Qt.Key.Key_Y):
        qtbot.keyClick(edit, key, Qt.KeyboardModifier.ControlModifier)
        assert not edit.text()
        qtbot.keyClick(edit, Qt.Key.Key_Return)
        assert not controller.ai_conversation.snapshot("shiyi").busy
    edit.insert("新账户新消息")
    qtbot.keyClick(edit, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: not controller.ai_conversation.snapshot("shiyi").busy)
    assert len(requests) == 1 + (history == "submitted")
    assert [m.content for m in requests[-1].messages if m.role == "user"] == ["新账户新消息"]


@pytest.mark.parametrize(("provider", "base"), [
    ("custom", "https://second.example/v1"),
    ("ollama", "http://localhost:11434/v1"),
])
def test_ui_fix_service_switch_cannot_undo_old_quick_message(app, qtbot, provider, base):
    controller, requests, _ = app
    floating = _open_quick_chat(controller)
    floating.edit.insert("原服务的草稿")
    controller.save_ai_settings(ai_enabled=True, ai_provider_id=provider, ai_base_url=base, ai_model="fixture")
    assert not floating.edit.isUndoAvailable() and not floating.edit.isRedoAvailable()
    qtbot.keyClick(floating.edit, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    qtbot.keyClick(floating.edit, Qt.Key.Key_Return)
    assert not floating.edit.text() and not requests
    assert not controller.ai_conversation.snapshot("shiyi").busy


@pytest.mark.parametrize("failure, newer", [("credentials", ""), ("read_timeout", "更新的草稿")])
def test_ui_r11_quick_failure_is_visible_and_preserves_newer_draft(app, qtbot, monkeypatch, failure, newer):
    controller, requests, release = app
    service = controller.ai_conversation

    class BrokenProvider:
        def stream(self, request, cancel):
            requests.append(request)
            release.wait(5)
            raise LLMProviderError(failure)

    monkeypatch.setattr(service, "_provider_factory", lambda *_: BrokenProvider())
    floating = _open_quick_chat(controller)
    raw = "  测试原文  "
    floating.edit.setText(raw)
    floating.send.click()
    assert controller.ui.chat_input is floating and not floating.send.isEnabled()
    floating.edit.setText(newer)
    qtbot.keyClick(floating.edit, Qt.Key.Key_Return)
    release.set()
    qtbot.waitUntil(lambda: floating.send.isEnabled())
    assert len(requests) == 1 and requests[0].messages[-1].content == raw.strip()
    assert floating.edit.text() == (newer or raw)
    assert floating.status.isVisible() and controller.ui.hub is None
    assert ("密钥" if failure == "credentials" else "超时") in floating.status.text()


def test_ui_r11_rejected_quick_message_and_handoff_preserve_both_drafts(app, monkeypatch):
    controller, _, _ = app
    _open_quick_chat(controller)
    hub = controller.ui.open_hub("chat")
    hub.page.message.setText("主控台未发")
    floating = controller.ui.open_chat_input("main")

    def reject(*_args):
        raise LLMProviderError("credentials")

    monkeypatch.setattr(controller.ai_conversation, "_provider_factory", reject)
    floating.edit.setText("快捷未发")
    floating.send.click()
    assert "密钥" in floating.status.text() and floating.edit.text() == "快捷未发"
    floating.findChild(QWidget, "petChatHistory").click()
    assert controller.ui.chat_input is None
    assert hub.page.message.text() == "主控台未发"
    hub.show_page("gallery")
    hub.show_page("chat")
    assert hub.page.quick_draft.isVisible()
    hub.page.quick_draft.click()
    assert hub.page.message.text() == "快捷未发"
    hub.page.quick_draft.click()
    assert hub.page.message.text() == "主控台未发"


@pytest.mark.parametrize("scenario", ["cancel", "replace", "credentials", "close", "hide"])
def test_ui_r11_stale_or_cancelled_quick_request_does_not_restore_text(app, qtbot, scenario):
    controller, _, release = app
    service = controller.ai_conversation
    floating = _open_quick_chat(controller)
    floating.edit.setText("旧请求")
    floating.send.click()
    qtbot.waitUntil(lambda: bool(service.snapshot("shiyi").partial_text))
    if scenario == "replace":
        assert controller.close_instance("main", persist=False)
        replacement = controller.add_instance_for_testing("main", pet_id="shiyi")
        replacement.window.show()
        floating = controller.ui.open_chat_input("main")
    elif scenario == "credentials":
        service.credentials_changed("custom")
    elif scenario == "cancel":
        service.cancel("shiyi")
    elif scenario == "hide":
        controller.window.hide()
    else:
        floating.close()
    release.set()
    qtbot.waitUntil(lambda: not service.snapshot("shiyi").busy)
    if scenario in {"close", "hide"}:
        assert controller.ui.chat_input is None
    else:
        assert controller.ui.chat_input is floating and not floating.edit.text()
        assert "失败" not in floating.status.text()
        assert service.snapshot("shiyi").messages == ()


@pytest.mark.parametrize("subtitles", [False, True])
def test_ui_r12_quick_reply_without_bubble_keeps_same_history(app, qtbot, monkeypatch, subtitles):
    controller, _, release = app
    floating = _open_quick_chat(controller)
    voice = controller.primary_instance.voice
    if subtitles:
        monkeypatch.setattr(voice, "begin_ai_stream", lambda: None)
    else:
        voice.voice_subtitles_enabled = False
    floating.edit.setText("无气泡回复")
    floating.send.click()
    assert "对话记录" in floating.status.text() and controller.ui.hub is None
    release.set()
    qtbot.waitUntil(lambda: floating.send.isEnabled())
    floating.edit.setText("下一条未发")
    floating.findChild(QWidget, "petChatHistory").click()
    page = controller.ui.hub.page
    assert page.pet_id == "shiyi" and page.message.text() == "下一条未发"
    assert "今天过得怎样" in page.transcript.toPlainText()


@pytest.mark.parametrize("char", ["字", "😀"])
def test_ui_r24_quick_input_counts_trimmed_codepoints(app, qtbot, char):
    controller, requests, release = app
    floating = _open_quick_chat(controller)
    floating.edit.setText(char * 2001)
    assert not floating.send.isEnabled() and "2000" in floating.status.text()
    qtbot.keyClick(floating.edit, Qt.Key.Key_Return)
    assert not controller.ai_conversation.snapshot("shiyi").busy
    floating.edit.setText(f"  {char * 2000}  ")
    assert floating.send.isEnabled()
    release.set()
    qtbot.keyClick(floating.edit, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: bool(requests))
    assert requests[0].messages[-1].content == char * 2000


def test_ui_r20_quick_chat_long_title_and_status_fit_work_area(app, qtbot, monkeypatch):
    from types import SimpleNamespace
    from shiyi_desktop_pet.ui import chat_input

    controller, _, _ = app
    area = QRect(0, 0, 640, 640)
    screens = [SimpleNamespace(availableGeometry=lambda: area)]
    monkeypatch.setattr(chat_input, "QGuiApplication", SimpleNamespace(screens=lambda: screens))
    name = "灵" * 64
    monkeypatch.setattr(controller.primary_instance.catalog, "display_name", name)
    monkeypatch.setattr(chat_input.PetChatInput, "_anchor_rect", lambda _: QRect(18, 20, 480, 568))
    panel = _open_quick_chat(controller)
    title = panel.findChild(QWidget, "petChatTitle")
    assert name in title.toolTip()
    panel.edit.setText("字" * 2001)
    qtbot.waitUntil(panel.status.isVisible)
    controller.qapp.processEvents()
    assert area.contains(panel.geometry())
    for widget in (panel.send, panel.edit, panel.status, panel.findChild(QWidget, "petChatClose"),
                   panel.findChild(QWidget, "petChatHistory")):
        mapped = QRect(widget.mapTo(panel, QPoint()), widget.size())
        assert widget.isVisible() and mapped.isValid() and panel.rect().contains(mapped)
    assert panel.status.height() >= panel.status.heightForWidth(panel.status.width())


def test_ui_r24_stream_keeps_original_bubble_owner_when_another_instance_is_visible(app, qtbot):
    controller, _, _ = app
    _open_quick_chat(controller)
    pet = controller.primary_instance
    second = controller.spawn_pet("shiyi", focus=False)
    second.window.show()
    page = controller.ui.open_hub("chat", instance_id=pet.instance_id).page
    page.message.setText("只发给最初实例")
    page.send.click()
    qtbot.waitUntil(lambda: bool(controller.ai_conversation.snapshot("shiyi").partial_text))
    assert "桌面字幕" in page.destination.text()
    pet.window.hide()
    assert page._matching_instance() is second
    assert "在此页显示回复" in page.destination.text()
    pet.window.show()
    pet.voice.cancel_ai_stream(pet.voice._utterance.grant)
    assert "在此页显示回复" in page.destination.text()


def test_ui_r07_local_drafts_preserve_ordinary_windows_paths(app):
    controller, _, _ = app
    _open_quick_chat(controller)
    hub = controller.ui.open_hub("chat")
    raw = r"请看看 C:\Users\Example\report.txt"
    hub.page.message.setText(raw)
    hub.show_page("gallery")
    hub.show_page("chat")
    assert hub.page.message.text() == raw


@pytest.mark.parametrize("raw", ["如何计算 token: 十二个汉字消耗多少？", "推荐 Cookie: 巧克力曲奇"])
def test_ui_fix_local_technical_text_round_trips_without_relaxing_log_filters(app, raw):
    from shiyi_desktop_pet.diagnostic_redaction import redact_draft_credentials, redact_sensitive_text

    controller, _, _ = app
    _open_quick_chat(controller)
    hub = controller.ui.open_hub("chat")
    page = hub.page
    page.message.setText(raw)
    page.persona_fields["background"].setPlainText(raw)
    page.select_pet("songyu")
    page.select_pet("shiyi")
    assert page.message.text() == raw and page.persona_fields["background"].toPlainText() == raw
    hub.show_page("gallery")
    hub.show_page("chat")
    assert hub.page.message.text() == raw
    assert hub.page.persona_fields["background"].toPlainText() == raw
    assert "[REDACTED_SECRET]" in redact_sensitive_text(raw)
    assert "sk-test-abcdefghijklmnop" not in redact_draft_credentials("sk-test-abcdefghijklmnop")


def test_ui_fix_quick_drafts_follow_service_scope_until_credential_rotation(app, qtbot):
    controller, _, _ = app
    _open_quick_chat(controller)
    page = controller.ui.open_hub("chat").page
    page.key.setText("fake-original-local-key")
    page._save_key()
    floating = controller.ui.open_chat_input("main")

    def switch(model):
        page.model.setText(model)
        page._save_config()
        assert controller.settings.ai_model == model
        assert controller.ui.chat_input is floating
        assert not floating.edit.isUndoAvailable() and not floating.edit.isRedoAvailable()

    first, second = "  推荐 Cookie: 巧克力曲奇  ", "另一个模型的私密草稿"
    floating.edit.insert(first)
    switch("other")
    assert not floating.edit.text()
    floating.edit.insert(second)
    switch("fixture")
    assert floating.edit.text() == first
    switch("other")
    assert floating.edit.text() == second
    page.key.setText("fake-replacement-local-key")
    page._save_key()
    assert not floating.edit.text()
    switch("fixture")
    qtbot.keyClick(floating.edit, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert not floating.edit.text()


@pytest.mark.parametrize("quick", [True, False])
def test_ui_fix_trailing_nonspace_past_qt_default_limit_blocks_send(app, qtbot, quick):
    controller, requests, _ = app
    floating = _open_quick_chat(controller)
    if quick:
        edit, send = floating.edit, floating.send
    else:
        page = controller.ui.open_hub("chat").page
        edit, send = page.message, page.send
    raw = "中" * 2000 + " " * 32768 + "尾"
    edit.setText(raw)
    assert edit.text() == raw and not send.isEnabled()
    qtbot.keyClick(edit, Qt.Key.Key_Return)
    assert not requests and not controller.ai_conversation.snapshot("shiyi").busy
    edit.setText(raw[:-1])
    assert send.isEnabled()
