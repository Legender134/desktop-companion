from threading import Event

import pytest
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtWidgets import QLineEdit, QWidget

from app_support import FakeHook, FakeStartup, FakeTray, MemorySettingsStore
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.llm_provider import CompletionFinish, TextDelta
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
