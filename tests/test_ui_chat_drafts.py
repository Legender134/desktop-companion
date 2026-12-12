"""Regression coverage for chat editor ownership, configuration and credential binding."""

from dataclasses import replace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QWidget

from shiyi_desktop_pet.ai_conversation import MAX_CHAT_INPUT_CHARS
from shiyi_desktop_pet.settings import SettingsStore
from test_ai_ui import app


def _enable(controller, *, base="http://localhost:11434/v1", model="fixture"):
    controller.save_ai_settings(ai_enabled=True, ai_provider_id="custom", ai_base_url=base, ai_model=model)


def _pick(picker, key):
    index = picker.findData(key)
    assert index >= 0
    picker.setCurrentIndex(index)
    picker.activated.emit(index)


def test_ui_r06_all_chat_routes_keep_drafts_with_their_recipient(app, qtbot):
    controller, requests, release = app
    _enable(controller)
    first = controller.primary_instance
    second = controller.spawn_pet("songyu")
    first.window.show()
    second.window.show()
    hub = controller.ui.open_hub("chat", instance_id=first.instance_id)
    page = hub.page
    page.message.setText("只给十一的草稿")
    _pick(hub.rail.findChild(QComboBox, "hubInstancePicker"), second.instance_id)
    assert page.pet_id == "songyu" and not page.message.text()
    page.message.setText("只给宋玉的草稿")
    _pick(page.target, first.pet_id)
    assert page.pet_id == "shiyi" and page.message.text() == "只给十一的草稿"

    floating = controller.ui.open_chat_input(second.instance_id)
    floating.edit.setText("快捷草稿")
    floating.findChild(QWidget, "petChatHistory").click()
    assert controller.ui.chat_input is None and page.pet_id == "songyu"
    assert page.message.text() == "只给宋玉的草稿"
    page.quick_draft.click()
    assert page.message.text() == "快捷草稿"
    page.quick_draft.click()
    assert page.message.text() == "只给宋玉的草稿"

    release.set()
    qtbot.keyClick(page.message, Qt.Key.Key_Return)
    service = controller.ai_conversation
    qtbot.waitUntil(lambda: bool(service.snapshot("songyu").messages) and not service.snapshot("songyu").busy)
    assert requests[-1].messages[-1].content == "只给宋玉的草稿"
    assert not service.snapshot("shiyi").messages
    assert not page.message.text()
    assert controller.ui.open_hub("chat", instance_id=first.instance_id) is hub
    assert page.message.text() == "只给十一的草稿"
    _pick(page.target, second.pet_id)
    assert not page.message.text()
    page.quick_draft.click()
    assert page.message.text() == "快捷草稿"


def test_ui_r06_removed_target_cannot_send_its_draft_to_fallback(app, monkeypatch):
    controller, requests, _ = app
    _enable(controller)
    hub = controller.ui.open_hub("chat")
    page = hub.page
    page.select_pet("songyu")
    page.message.setText("被移除灵伴的草稿")
    snapshot = controller._pet_snapshot
    monkeypatch.setattr(controller, "_pet_snapshot",
                        replace(snapshot, pets=tuple(pet for pet in snapshot.pets if pet.pet_id != "songyu")))
    # Before the picker is rebuilt, sending still checks the live registry.
    page._send()
    assert page.message.text() == "被移除灵伴的草稿"
    hub.refresh()
    assert page.pet_id != "songyu" and not page.message.text()
    page._send()
    assert not requests


def test_ui_r07_message_and_persona_return_after_page_destruction(app, qapp):
    controller, _, _ = app
    _enable(controller)
    hub = controller.ui.open_hub("chat")
    page = hub.page
    page.message.setText("  未发消息  ")
    page.persona_fields["style"].setPlainText("未保存的语气\n仍可继续编辑")
    hub.show_page("gallery")
    qapp.processEvents()
    hub.show_page("chat")
    assert hub.page is not page
    assert hub.page.message.text() == "  未发消息  "
    assert hub.page.persona_fields["style"].toPlainText() == "未保存的语气\n仍可继续编辑"
    assert controller.ai_persona(hub.page.pet_id).style != "未保存的语气\n仍可继续编辑"

    canary = "fixture-key-should-not-enter-drafts"
    hub.page.key.setText(canary)
    hub.page.message.setText(f"附带 {canary}")
    hub.page.persona_fields["background"].setPlainText(canary)
    hub.show_page("gallery")
    assert canary not in repr(hub.chat_drafts)
    assert canary not in repr(hub.persona_drafts)
    hub.show_page("chat")
    assert not hub.page.key.text()


def test_ui_r08_credential_rotation_invalidates_unmounted_editor_drafts(app):
    controller, _, _ = app
    _enable(controller)
    hub = controller.ui.open_hub("chat")
    hub.page.message.setText("尚未创建会话的旧账户草稿")
    hub.show_page("gallery")
    assert hub.chat_drafts
    controller.ai_conversation.credentials_changed("custom")
    assert not hub.chat_drafts
    hub.show_page("chat")
    assert not hub.page.message.text()


@pytest.mark.parametrize("operation", ["change-preset", "clear", "replace"])
def test_ui_r08_discarded_key_cannot_be_saved_as_part_of_a_draft(app, operation):
    controller, _, _ = app
    _enable(controller)
    hub = controller.ui.open_hub("chat")
    page = hub.page
    canary = "fixture-discarded-secret-canary"
    page.key.setText(canary)
    if operation != "change-preset":
        page._save_key()
    page.message.setText(f"消息含有 {canary}")
    page.persona_fields["background"].setPlainText(f"背景含有 {canary}")
    page.persona_fields["style"].setPlainText("仍然保留的原创语气")
    if operation == "change-preset":
        _pick(page.provider, "ollama")
    elif operation == "clear":
        page._clear_key()
    else:
        page.key.setText("fixture-replacement-secret")
        page._save_key()
    assert not page.key.text()
    assert canary not in page.message.text()
    assert canary not in page.persona_fields["background"].toPlainText()
    assert page.persona_fields["style"].toPlainText() == "仍然保留的原创语气"
    hub.show_page("gallery")
    assert canary not in repr(hub.chat_drafts)
    assert canary not in repr(hub.persona_drafts)
    hub.show_page("chat")
    page = hub.page
    page._save_persona()
    assert canary not in controller.ai_persona(page.pet_id).background
    assert controller.ai_persona(page.pet_id).style == "仍然保留的原创语气"


@pytest.mark.parametrize("operation", ["replace", "delete"])
def test_ui_r08_scoped_drafts_and_all_related_histories_rotate(app, qtbot, operation):
    controller, _, release = app
    _enable(controller)
    hub = controller.ui.open_hub("chat")
    page = hub.page
    page.key.setText("fixture-old-account-credential")
    page._save_key()
    service = controller.ai_conversation
    release.set()
    old_sessions = {}
    for pet_id in ("shiyi", "songyu"):
        assert service.submit(pet_id, f"旧账户对话 {pet_id}")
        qtbot.waitUntil(lambda: not service.snapshot(pet_id).busy)
        old_sessions[pet_id] = service._current_session(pet_id).id
        page.select_pet(pet_id)
        page.message.setText(f"旧账户草稿 {pet_id}")

    _enable(controller, base="http://localhost:11434/other", model="other")
    assert not page.message.text()
    page.select_pet("shiyi")
    assert not page.message.text() and not page.transcript.toPlainText()
    _enable(controller)
    assert page.message.text() == "旧账户草稿 shiyi"

    if operation == "replace":
        page.key.setText("fixture-new-account-credential")
        page._save_key()
    else:
        page._clear_key()
    for pet_id in old_sessions:
        page.select_pet(pet_id)
        assert not page.message.text() and not service.snapshot(pet_id).messages
        assert service._current_session(pet_id).id != old_sessions[pet_id]
    assert not hub.chat_drafts


def test_ui_r09_pending_disable_and_failed_config_save_block_both_send_routes(app, qtbot, monkeypatch):
    controller, requests, _ = app
    _enable(controller)
    page = controller.ui.open_hub("chat").page
    page.message.setText("保持原草稿")
    page.enabled.setChecked(False)
    qtbot.mouseClick(page.send, Qt.MouseButton.LeftButton)
    qtbot.keyClick(page.message, Qt.Key.Key_Return)
    assert not page.send.isEnabled() and page.pending_status.isVisible()
    assert controller.settings.ai_enabled and not controller.ai_conversation.snapshot(page.pet_id).busy
    assert not requests and page.message.text() == "保持原草稿"

    page.enabled.setChecked(True)
    assert page.send.isEnabled()
    original = controller.settings.ai_base_url
    page.base_url.setText("https://provider-b.example/v1")

    def fail_save(**_kwargs):
        raise OSError("test write failure")

    monkeypatch.setattr(controller, "save_ai_settings", fail_save)
    page._save_config()
    qtbot.keyClick(page.message, Qt.Key.Key_Enter)
    assert not requests and controller.settings.ai_base_url == original
    assert original in page.destination.text()
    assert "provider-b.example" in page.draft_destination.text()
    assert "无法保存" in page.provider_status.text() and page.pending_status.isVisible()
    assert page.message.text() == "保持原草稿"


def test_ui_r10_binding_matches_origin_and_same_provider_keeps_edits(app, qtbot):
    controller, _, release = app
    _enable(controller, base="https://provider-a.example/v1")
    page = controller.ui.open_hub("chat").page
    page.key.setText("fixture-origin-a-credential")
    page._save_key()
    release.set()
    service = controller.ai_conversation
    assert service.submit("shiyi", "原服务对话")
    qtbot.waitUntil(lambda: not service.snapshot("shiyi").busy)
    session = service._current_session("shiyi").id

    page.base_url.setText("https://provider-b.example/api")
    page.model.setText("new-model")
    page.key.setText("fixture-origin-b-credential")
    _pick(page.provider, "custom")
    assert page.base_url.text() == "https://provider-b.example/api"
    assert page.model.text() == "new-model" and page.key.text() == "fixture-origin-b-credential"
    assert "替换" in page.key_status.text() and "清除" in page.key_status.text()
    page._save_key()
    page._clear_key()
    assert "请先保存聊天服务" in page.provider_status.text()
    assert controller.secret_store.get_secret("custom", origin="https://provider-a.example") == (
        "fixture-origin-a-credential"
    )
    assert controller.secret_store.get_secret("custom", origin="https://provider-b.example") is None
    assert service._current_session("shiyi").id == session and service.snapshot("shiyi").messages

    page.base_url.setText("https://PROVIDER-A.example:443/different-path")
    page.key.setText("fixture-origin-a-replacement")
    page._save_key()
    assert controller.secret_store.get_secret("custom", origin="https://provider-a.example") == (
        "fixture-origin-a-replacement"
    )
    assert controller.settings.ai_base_url == "https://provider-a.example/v1"
    assert service._current_session("shiyi").id != session
    assert not service.snapshot("shiyi").messages


def test_ui_review_p1_03_typed_key_stays_with_its_original_origin(app):
    controller, _, _ = app
    _enable(controller, base="https://provider-a.example/v1")
    page = controller.ui.open_hub("chat").page
    page.key.setText("fixture-only-for-origin-a")
    page.base_url.setText("https://PROVIDER-A.example:443/other")
    assert page.key.text() == "fixture-only-for-origin-a"
    page.base_url.setText("https://provider-b.example/v1")
    page._save_config()
    page._save_key()
    assert not page.key.text()
    assert controller.settings.ai_base_url == "https://provider-b.example/v1"
    assert controller.secret_store.get_secret("custom", origin="https://provider-b.example") is None

    page.key.setText("fixture-only-for-origin-b")
    page._save_key()
    assert controller.secret_store.get_secret("custom", origin="https://provider-b.example") == (
        "fixture-only-for-origin-b"
    )


@pytest.mark.parametrize("key_edit", ["backspace", "repeated-backspace", "replace"])
def test_ui_review_p1_03_deleted_candidate_cannot_reach_settings_ini(app, qtbot, tmp_path, key_edit):
    controller, _, _ = app
    controller.settings_store = store = SettingsStore(tmp_path / "settings.ini")
    _enable(controller)
    hub = controller.ui.open_hub("chat")
    page = hub.page
    canary = "fixture-typed-only-secret"
    qtbot.keyClicks(page.key, canary)
    page.message.setText(f"聊天内容 {canary}")
    page.persona_fields["background"].setPlainText(f"角色背景 {canary}")
    if key_edit == "repeated-backspace":
        for _ in canary:
            qtbot.keyClick(page.key, Qt.Key.Key_Backspace)
    elif key_edit == "backspace":
        page.key.selectAll()
        qtbot.keyClick(page.key, Qt.Key.Key_Backspace)
    else:
        page.key.selectAll()
        qtbot.keyClicks(page.key, "new-secret")
    if key_edit != "replace":
        qtbot.keyClick(page.key, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        assert not page.key.text()

    hub.show_page("gallery")
    assert not page.key.text()
    assert canary not in repr(hub.chat_drafts)
    assert canary not in repr(hub.persona_drafts)
    hub.show_page("chat")
    page = hub.page
    page._save_persona()
    assert "角色背景" in controller.ai_persona(page.pet_id).background
    assert "聊天内容" in page.message.text()
    assert canary not in store.path.read_text(encoding="utf-8-sig")
    assert canary not in store.load().ai_persona_overrides[page.pet_id].background


def test_ui_review_p1_03_retiring_key_discards_hidden_editor_undo(app, qtbot):
    controller, _, _ = app
    _enable(controller)
    page = controller.ui.open_hub("chat").page
    canary = "fixture-previously-deleted-from-editors"
    page.key.setText(canary)
    background = page.persona_fields["background"]
    page.message.setText(canary)
    background.setPlainText(canary)
    for editor in (page.message, background):
        editor.selectAll()
        qtbot.keyClicks(editor, "safe")
    assert page.message.isUndoAvailable()
    assert background.document().isUndoAvailable()
    page.key.selectAll()
    qtbot.keyClick(page.key, Qt.Key.Key_Backspace)
    for editor in (page.message, background):
        qtbot.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert page.message.text() == background.toPlainText() == "safe"


def test_ui_fix_erasing_a_typo_does_not_replace_letters_in_public_fields_or_drafts(app, qtbot):
    controller, _, _ = app
    _enable(controller)
    hub = controller.ui.open_hub("chat")
    page = hub.page
    message = "A bearer of bad news is still a messenger."
    page.message.setText(message)
    page.persona_fields["background"].setPlainText("An apple")
    qtbot.keyClicks(page.key, "a")
    qtbot.keyClick(page.key, Qt.Key.Key_Backspace)
    assert page.base_url.text() == controller.settings.ai_base_url and page.send.isEnabled()
    hub.show_page("gallery")
    hub.show_page("chat")
    assert hub.page.message.text() == message
    assert hub.page.persona_fields["background"].toPlainText() == "An apple"


@pytest.mark.parametrize("char", ["中", "😀"])
def test_ui_r24_chat_composer_uses_python_character_count(app, qtbot, char):
    controller, requests, release = app
    _enable(controller)
    page = controller.ui.open_hub("chat").page
    at_limit = char * MAX_CHAT_INPUT_CHARS
    page.message.setText(at_limit + char)
    assert len(page.message.text()) == MAX_CHAT_INPUT_CHARS + 1
    assert not page.send.isEnabled() and str(MAX_CHAT_INPUT_CHARS) in page.chat_status.text()
    qtbot.keyClick(page.message, Qt.Key.Key_Return)
    assert not requests
    page.message.setText(at_limit)
    assert page.send.isEnabled()
    release.set()
    qtbot.keyClick(page.message, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: bool(requests))
    assert requests[-1].messages[-1].content == at_limit and not page.message.text()


def test_ui_r24_chat_destination_tracks_visibility_and_actual_bubble(app, qtbot, monkeypatch):
    controller, _, release = app
    _enable(controller)
    pet = controller.primary_instance
    pet.window.show()
    page = controller.ui.open_hub("chat").page
    assert "桌面字幕" in page.destination.text()
    pet.window.hide()
    assert "在此页显示回复" in page.destination.text()
    pet.window.show()
    assert "桌面字幕" in page.destination.text()
    pet.window.showMinimized()
    assert "在此页显示回复" in page.destination.text()
    pet.window.showNormal()
    assert "桌面字幕" in page.destination.text()

    monkeypatch.setattr(pet.voice, "begin_ai_stream", lambda: None)
    page.message.setText("仅在对话页查看回复")
    page.send.click()
    assert "在此页显示回复" in page.destination.text()
    release.set()
    qtbot.waitUntil(lambda: "今天过得怎样？" in page.transcript.toPlainText())
