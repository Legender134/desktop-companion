"""Regressions for per-instance window flags and shared setting scopes."""

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

from shiyi_desktop_pet.menu_controller import MenuCommand
from test_ui_surfaces import button, library, make_app, quick


def _qt_topmost(instance):
    return bool(instance.window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)


def _set_pinned(app, instance, enabled):
    app.ui.run(MenuCommand("toggle", enabled, "always_on_top"), instance_id=instance.instance_id)


def test_ui_r15_pin_hide_keeps_quick_draft_but_real_hide_closes(make_app, qapp, qtbot):
    app = make_app(ai_enabled=True)
    pet = app.primary_instance
    pet.window.show()
    panel = app.ui.open_chat_input(pet.instance_id)
    assert panel is not None
    draft = "未发送的输入🌙"
    panel.edit.setText(draft)
    panel.edit.setCursorPosition(3)

    for step in range(20):
        enabled = bool(step % 2)
        _set_pinned(app, pet, enabled)
        qapp.processEvents()
        assert pet.window.isVisible() and _qt_topmost(pet) is enabled
        assert not pet._applying_pin
        assert app.ui.chat_input is panel and panel.isVisible()
        assert panel.edit.text() == draft and panel.edit.cursorPosition() == 3

    qtbot.keyClicks(panel.edit, "abc")
    assert panel.edit.text() == draft[:3] + "abc" + draft[3:]
    pet.window.hide()
    assert app.ui.chat_input is None


@pytest.mark.parametrize("visible", [True, False])
def test_ui_r16_promoting_secondary_synchronizes_pin_flag_and_control(make_app, visible):
    app = make_app(always_on_top=True)
    first = app.primary_instance
    second = app.spawn_pet("songyu", focus=False)
    second.window.setVisible(visible)
    hub = app.ui.open_hub("display", instance_id=second.instance_id)

    _set_pinned(app, second, False)
    assert not second.always_on_top and not _qt_topmost(second)
    assert not button(hub.page, "always_on_top").isChecked()
    assert first.always_on_top and _qt_topmost(first)

    assert app.set_primary(second.instance_id)
    assert app.primary_instance is second
    assert second.always_on_top == app.settings.always_on_top == _qt_topmost(second)
    assert button(hub.page, "always_on_top").isChecked()
    assert second.window.isVisible() == visible


@pytest.mark.parametrize(("state", "persist"), [
    ("normal", True), ("minimized", True), ("hidden", True), ("normal", False),
])
def test_ui_fix_closing_primary_syncs_replacement_pin_and_preserves_state(make_app, state, persist):
    app = make_app(always_on_top=True, ui_theme="light")
    first = app.primary_instance
    pet = app.spawn_pet("songyu", focus=False)
    _set_pinned(app, pet, False)
    {"normal": pet.window.showNormal, "minimized": pet.window.showMinimized,
     "hidden": pet.window.hide}[state]()
    hub = app.ui.open_hub("display", instance_id=pet.instance_id)
    assert not pet.always_on_top and not _qt_topmost(pet)
    writes = len(app.settings_store.saved)
    assert app.close_instance(first.instance_id, persist=persist)
    if not persist:
        assert len(app.settings_store.saved) == writes

    def assert_promoted():
        assert app.primary_instance is pet
        assert app.settings.always_on_top and pet.always_on_top and _qt_topmost(pet)
        assert button(hub.page, "always_on_top").isChecked()
        assert pet.window.isVisible() == (state != "hidden")
        assert pet.window.isMinimized() == (state == "minimized")

    assert_promoted()
    app.dispatch_menu(MenuCommand("ui_theme", "dark"))
    assert_promoted()
    # Re-selecting the current primary must also repair an out-of-sync Qt flag.
    pet.always_on_top = False
    pet._apply_pin()
    pet.always_on_top = True
    assert not _qt_topmost(pet)
    assert app.set_primary(pet.instance_id)
    assert_promoted()


def test_ui_r24_reply_destination_tracks_visibility_and_matching_instance(make_app):
    app = make_app(ai_enabled=True, voice_subtitles_enabled=True)
    first = app.primary_instance
    first.window.show()
    second = app.spawn_pet(first.pet_id, focus=False)
    second.window.hide()
    page = app.ui.open_hub("chat", instance_id=first.instance_id).page
    page.message.setText("保留当前草稿")

    def assert_delivery(expected):
        assert page._matching_instance() is expected
        assert ("桌面字幕" in page.destination.text()) is (expected is not None)
        assert page.message.text() == "保留当前草稿"

    assert_delivery(first)
    first.window.showMinimized()
    assert_delivery(None)
    first.window.showNormal()
    assert_delivery(first)
    first.window.hide()
    assert_delivery(None)
    second.window.show()
    assert_delivery(second)
    first.window.show()
    assert_delivery(first)


def test_ui_r27_scope_labels_match_runtime_settings(make_app):
    app = make_app("ziling")
    first = app.primary_instance
    second = app.spawn_pet("ziling", focus=False)
    hub = app.ui.open_hub("full_settings", instance_id=first.instance_id)
    page = hub.page
    texts = [item.text() for item in page.findChildren(QLabel)]
    assert any("形态权重适用于当前角色的所有实例" in text for text in texts)
    assert any("动作权重和单独静音适用于当前角色的所有实例" in text for text in texts)

    page.search.setText("pipaCast")
    item, = page._visible_rows
    item.weight.spin.setValue(37)
    assert first._effective_action_weight("pipaCast", 1) == second._effective_action_weight("pipaCast", 1) == 37
    assert all(pet._action_has_dedicated_audio("pipaCast") for pet in (first, second))
    button(page, "tuningBatch_mute").click()
    button(page, "tuningBatch_mute").click()
    assert not any(pet._action_has_dedicated_audio("pipaCast") for pet in (first, second))

    button(page, "tuningOpenVoice").click()
    assert hub.page_key == "behavior"
    button(hub.page, "voice_subtitles_enabled").click()
    assert not first.settings.voice_subtitles_enabled and not second.settings.voice_subtitles_enabled
    hub.show_page("display")
    assert "当前桌面实例" in button(hub.page, "always_on_top").accessibleDescription()
    button(hub.page, "scale_150").click()
    assert first.scale_percent == 150 and second.scale_percent != 150
    hub.show_page("behavior")
    texts = [item.text() for item in hub.page.findChildren(QLabel)]
    assert any("行为与声音偏好适用于全部灵伴" in text for text in texts)
    hub.close()

    popover = quick(app)
    assert "当前桌面实例" in button(popover, "pin").accessibleDescription()
    assert "全部灵伴" in button(popover, "sound").accessibleDescription()
    assert "全部灵伴" in button(popover, "voice_subtitles_enabled").accessibleDescription()
