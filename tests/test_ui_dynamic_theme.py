import pytest
from PySide6.QtCore import QItemSelectionModel
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QComboBox

from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.ui.icons import icon
from shiyi_desktop_pet.ui.slim_tray_menu import SlimTrayMenu
from shiyi_desktop_pet.ui.theme import contrast
from test_ui_surfaces import library, make_app


def _top_edge_color(widget):
    image = widget.grab().toImage()
    return image.pixelColor(image.width() // 2, 0)


def _check_combo(qapp, qtbot, combo, theme):
    roles = QPalette.ColorRole
    assert combo.count() >= 2 and combo.isVisible()
    combo.window().activateWindow()
    qtbot.waitUntil(combo.window().isActiveWindow)
    combo.clearFocus()
    qapp.processEvents()
    palette = combo.palette()
    assert palette.color(roles.Button) == QColor(theme.canvas)
    assert palette.color(roles.ButtonText) == QColor(theme.text)
    assert contrast(palette.color(roles.ButtonText).name(), palette.color(roles.Button).name()) >= 4.5
    assert _top_edge_color(combo) == QColor(theme.line)

    combo.setFocus()
    qtbot.waitUntil(combo.hasFocus)
    assert _top_edge_color(combo) == QColor(theme.accent)
    try:
        combo.showPopup()
        view = combo.view()
        qtbot.waitUntil(view.isVisible)
        view.selectionModel().select(view.currentIndex(), QItemSelectionModel.SelectionFlag.ClearAndSelect)
        assert view.selectionModel().isSelected(view.currentIndex())
        palette = view.viewport().palette()
        for role, color in (
            (roles.Base, theme.panel), (roles.Text, theme.text),
            (roles.Highlight, theme.accent), (roles.HighlightedText, theme.on_accent),
        ):
            assert palette.color(role) == QColor(color)
        assert contrast(palette.color(roles.Text).name(), palette.color(roles.Base).name()) >= 4.5
        assert contrast(palette.color(roles.HighlightedText).name(), palette.color(roles.Highlight).name()) >= 4.5
    finally:
        combo.hidePopup()

    combo.setEnabled(False)
    palette = combo.palette()
    assert palette.color(QPalette.ColorGroup.Disabled, roles.Button) == QColor(theme.elevated)
    assert palette.color(QPalette.ColorGroup.Disabled, roles.ButtonText) == QColor(theme.muted)
    combo.setEnabled(True)


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_ui_r22_combo_colors_are_readable_across_hub_pages(qapp, qtbot, make_app, mode):
    app = make_app("ziling", ui_theme=mode)
    app.spawn_pet("songyu")
    hub = app.ui.open_hub("display")
    qtbot.waitUntil(hub.isActiveWindow)
    assert hub.theme.dark is (mode == "dark")
    _check_combo(qapp, qtbot, hub.findChild(QComboBox, "hubInstancePicker"), hub.theme)

    owner = next(combo for combo in hub.page.findChildren(QComboBox) if combo.accessibleName() == "跟随的灵伴实例")
    hub.scroll.ensureWidgetVisible(owner)
    _check_combo(qapp, qtbot, owner, hub.theme)

    hub.show_page("chat")
    hub.page._show_provider()
    for combo in (hub.page.target, hub.page.provider):
        if combo.isVisible():
            hub.scroll.ensureWidgetVisible(combo)
            _check_combo(qapp, qtbot, combo, hub.theme)

    hub.show_page("full_settings")
    _check_combo(qapp, qtbot, hub.page.form_filter, hub.page.target_theme)


def _icon_matches(actual, symbol, color):
    return actual.pixmap(16, 16).toImage() == icon(symbol, color).pixmap(16, 16).toImage()


def test_ui_r25_update_theme_recolors_existing_icons_and_keeps_feedback_focus(make_app, qtbot, monkeypatch):
    app = make_app("ziling", ui_theme="light")
    checks = []
    monkeypatch.setattr(app.updater, "check_for_updates", lambda *, silent: checks.append(silent))
    hub = app.ui.open_hub("updates_feedback")
    qtbot.waitUntil(hub.isActiveWindow)
    page = hub.page
    check, folder, submit = page.check_btn, page.open_folder_btn, page.submit_btn
    before = folder.icon().pixmap(16, 16).toImage()
    page.content_edit.setPlainText("换肤时保留反馈草稿")
    page.contact_edit.setText("example@example.com")
    page.contact_edit.setFocus()
    page.contact_edit.setCursorPosition(4)
    assert page.contact_edit.hasFocus()

    for mode in ("dark", "light", "dark"):
        app.dispatch_menu(MenuCommand("ui_theme", mode))
        assert hub.theme.dark is (mode == "dark")
        assert hub.page is page and page.check_btn is check and page.open_folder_btn is folder
        assert page.submit_btn is submit and page.contact_edit.hasFocus()
        assert all(control.theme == hub.theme for control in (check, folder, submit, page.diag_switch))
        assert _icon_matches(check.icon(), "update", hub.theme.on_accent)
        assert _icon_matches(submit.icon(), "feedback", hub.theme.on_accent)
        assert _icon_matches(folder.icon(), "folder", hub.theme.accent)
        assert (folder.icon().pixmap(16, 16).toImage() == before) is (mode == "light")
        assert page.content_edit.toPlainText() == "换肤时保留反馈草稿"
        assert page.contact_edit.text() == "example@example.com" and page.contact_edit.cursorPosition() == 4
    check.click()
    assert checks == [False]


def test_ui_r25_empty_tray_follows_theme_and_clears_instance_state(make_app, qtbot):
    app = make_app("ziling", ui_theme="light", always_on_top=True)
    tray = SlimTrayMenu(app.ui)
    qtbot.addWidget(tray)
    tray._opened()
    assert tray.switches["always_on_top"].isChecked()
    assert any(action.isChecked() for action in tray.pet_menu.actions())
    first_icon = tray.open_hub.icon().pixmap(16, 16).toImage()
    app.close_instance(app.primary_instance.instance_id)

    try:
        for mode in ("dark", "light", "dark"):
            app.dispatch_menu(MenuCommand("ui_theme", mode))
            assert tray._theme.dark is (mode == "dark")
            assert tray.header.text() == "桌面灵伴"
            assert [action.text() for action in tray.desktop_menu.actions()] == ["召唤到桌面"]
            assert not tray.center.isEnabled() and not tray.speak.isEnabled() and not tray.speak.isVisible()
            assert all(not action.isEnabled() and not action.isChecked() for action in tray.switches.values())
            assert all(not action.isChecked() for action in tray.pet_menu.actions())
            assert _icon_matches(tray.open_hub.icon(), "hub", tray._theme.accent)
            assert _icon_matches(tray.quit.icon(), "exit", tray._theme.muted)
        assert tray.open_hub.icon().pixmap(16, 16).toImage() != first_icon
    finally:
        tray._closed()
        # The shared fixture closes the primary window after shutdown.
        app.spawn_pet("ziling")
