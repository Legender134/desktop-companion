from PySide6.QtCore import QPoint, Qt, QTimer

from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.ui.widgets import ScaleControl
from test_ui_surfaces import library, make_app, quick


def _drag_to_181(popover):
    control = popover.scroll.widget().findChild(ScaleControl)
    control.slider.setSliderDown(True)
    control.slider.setSliderPosition(181)
    return control


def test_ui_r03_forced_rebuild_cancels_drag_before_detaching(make_app, qtbot):
    app = make_app()
    pet = app.primary_instance
    popover = quick(app)
    committed = pet.scale_percent
    original_geometry = pet.window.geometry()
    original_content = popover.scroll.widget()
    with qtbot.captureExceptions() as exceptions:
        control = _drag_to_181(popover)
        assert pet.window.scale_percent == 181
        app.ui.refresh(force=True)
        control.slider.sliderReleased.emit()
        for _ in range(3):
            app.ui.refresh(force=True)
    assert not exceptions
    assert app.ui.popover is popover and popover.isVisible()
    assert popover.scroll.widget() is not original_content
    assert popover.scroll.widget().findChild(ScaleControl).slider.value() == committed
    assert pet._preview_scale_percent is None
    assert pet.scale_percent == pet.window.scale_percent == committed
    assert pet.window.geometry() == original_geometry


def test_ui_r04_theme_rebuild_uses_latest_anchor_and_applies_nested_refresh(make_app, qtbot, monkeypatch):
    app = make_app(ui_theme="light")
    pet = app.primary_instance
    popover = quick(app)
    anchor = pet.window.global_anchor()
    header = popover._header
    rebuilt_themes = []

    def complete_preview():
        pet.window.move_anchor(anchor + QPoint(27, 14))
        app.ui.reanchor_popover(pet.instance_id)

    def nested_completion(layout):
        rebuilt_themes.append(popover.theme.dark)
        header(layout)
        if len(rebuilt_themes) == 1:
            pet.window.move_anchor(anchor + QPoint(10, 9))
            app.ui.reanchor_popover(pet.instance_id)
            complete_preview()
            app.dispatch_menu(MenuCommand("ui_theme", "light"))
            QTimer.singleShot(0, popover, complete_preview)

    monkeypatch.setattr(popover, "_header", nested_completion)
    with qtbot.captureExceptions() as exceptions:
        _drag_to_181(popover)
        assert pet.window.scale_percent == 181
        app.dispatch_menu(MenuCommand("ui_theme", "dark"))
        assert popover._body == pet.window.body_global_rect().toAlignedRect()
        qtbot.waitUntil(lambda: len(rebuilt_themes) >= 2)
    assert not exceptions
    assert rebuilt_themes == [True, False]
    assert app.ui.popover is popover and popover.isVisible()
    assert popover.scroll.widget().findChild(ScaleControl) is not None
    assert pet._preview_scale_percent is None
    assert pet.window.scale_percent == pet.scale_percent
    assert popover._body == pet.window.body_global_rect().toAlignedRect()
    settled = popover.geometry()
    app.ui.reanchor_popover(pet.instance_id)
    assert popover.geometry() == settled


def test_ui_r23_restores_slider_and_spinbox_focus_through_keyboard_commits(make_app, qtbot):
    app = make_app()
    popover = quick(app)
    qtbot.waitUntil(popover.isActiveWindow)
    current = popover.scroll.widget().findChild(ScaleControl)
    current.slider.setFocus()
    original_scale = app.settings.scale_percent

    for step in range(1, 4):
        qtbot.keyClick(current.slider, Qt.Key.Key_Right)
        renewed = popover.scroll.widget().findChild(ScaleControl)
        assert renewed is current and renewed.slider.hasFocus()
        expected = original_scale + step * renewed.slider.singleStep()
        assert renewed.slider.value() == expected
        qtbot.waitUntil(lambda target=expected: app.settings.scale_percent == target, timeout=1000)
        assert popover.scroll.widget().findChild(ScaleControl) is current and current.slider.hasFocus()
        viewport = popover.scroll.viewport()
        assert viewport.rect().contains(current.slider.mapTo(viewport, current.slider.rect().center()))

    current.spinbox.setFocus()
    current.spinbox.selectAll()
    qtbot.keyClicks(current.spinbox, "181")
    qtbot.keyClick(current.spinbox, Qt.Key.Key_Return)
    renewed = popover.scroll.widget().findChild(ScaleControl)
    assert renewed is current and renewed.spinbox.hasFocus()
    assert renewed.spinbox.value() == app.settings.scale_percent == 181


def test_ui_r23_escape_is_local_and_first_cancels_active_preview(make_app, qtbot):
    app = make_app()
    hub = app.ui.open_hub("full_settings")
    popover = quick(app)
    hub.activateWindow()
    qtbot.waitUntil(hub.isActiveWindow)
    qtbot.keyClick(hub.page, Qt.Key.Key_Escape)
    assert app.ui.popover is popover and popover.isVisible()

    popover.activateWindow()
    qtbot.waitUntil(popover.isActiveWindow)
    slider = popover.scroll.widget().findChild(ScaleControl).slider
    slider.setFocus()
    _drag_to_181(popover)
    assert app.primary_instance.window.scale_percent == 181
    qtbot.keyClick(slider, Qt.Key.Key_Escape)
    assert app.ui.popover is popover and popover.isVisible()
    assert app.primary_instance._preview_scale_percent is None
    assert slider.value() == app.settings.scale_percent
    qtbot.keyClick(slider, Qt.Key.Key_Escape)
    assert app.ui.popover is None


def test_quick_popover_is_draggable_and_keeps_manual_position_across_refresh_and_reanchor(make_app, qtbot):
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QLabel

    app = make_app()
    pet = app.primary_instance
    popover = quick(app)
    initial_pos = popover.pos()
    badge = popover.scroll.widget().findChild(QLabel, "formBadge")
    assert badge is not None and badge.cursor().shape() == Qt.CursorShape.OpenHandCursor

    # Dragging the header moves the popover smoothly.
    start_local = QPointF(badge.rect().center())
    start_global = QPointF(badge.mapToGlobal(badge.rect().center()))
    delta = QPointF(90, 55)
    press = QMouseEvent(
        QEvent.Type.MouseButtonPress, start_local, start_global,
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    move = QMouseEvent(
        QEvent.Type.MouseMove, start_local + delta, start_global + delta,
        Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    release = QMouseEvent(
        QEvent.Type.MouseButtonRelease, start_local + delta, start_global + delta,
        Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
    )
    popover.eventFilter(badge, press)
    assert popover.eventFilter(badge, move) is True
    assert popover._dragging and popover._user_moved
    assert popover.cursor().shape() == Qt.CursorShape.ClosedHandCursor
    assert popover.eventFilter(badge, release) is True
    assert not popover._dragging
    moved_pos = popover.pos()
    assert moved_pos != initial_pos

    # Pet reanchor and content refresh must preserve the user's dragged position.
    app.ui.reanchor_popover(pet.instance_id)
    assert popover.pos() == moved_pos
    popover.refresh()
    assert popover.pos() == moved_pos

    # Interactive controls (like the scale slider) remain draggable without moving the popover.
    slider = popover.scroll.widget().findChild(ScaleControl).slider
    slider_center = QPointF(slider.rect().center())
    slider_global = QPointF(slider.mapToGlobal(slider.rect().center()))
    slider_press = QMouseEvent(
        QEvent.Type.MouseButtonPress, slider_center, slider_global,
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    slider_move = QMouseEvent(
        QEvent.Type.MouseMove, slider_center + QPointF(40, 0), slider_global + QPointF(40, 0),
        Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    popover.eventFilter(slider, slider_press)
    assert popover.eventFilter(slider, slider_move) is False
    assert popover.pos() == moved_pos

    # Closing and opening freshly resets manual placement back near the pet.
    popover.close()
    reopened = quick(app)
    assert not reopened._user_moved
    assert reopened.pos() == initial_pos
