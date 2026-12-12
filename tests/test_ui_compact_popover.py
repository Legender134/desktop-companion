"""Check the quick popover's real widget rectangles on small work areas."""

from types import SimpleNamespace

from PySide6.QtCore import QPoint, QRect, QRectF
from PySide6.QtWidgets import QApplication

from test_ui_surfaces import button, library, make_app, quick


def _open_in_area(app, qapp, monkeypatch, area, body):
    screen = SimpleNamespace(availableGeometry=lambda: QRect(area))
    monkeypatch.setattr(QApplication, "screens", lambda: [screen])
    monkeypatch.setattr(app.window, "body_global_rect", lambda: QRectF(body))
    popover = quick(app)
    qapp.processEvents()
    assert area.contains(popover.geometry())
    assert popover.scroll.widget().width() == popover.scroll.viewport().width()
    return popover


def _inside_viewport(popover, object_name):
    viewport = popover.scroll.viewport()
    control = button(popover, object_name)
    assert control.isVisible() and control.isEnabled()
    bounds = QRect(control.mapTo(viewport, QPoint()), control.size())
    assert viewport.rect().contains(bounds), (object_name, viewport.rect(), bounds)
    return bounds


def _check_quit(popover, qapp):
    quit_button = button(popover, "quit")
    geometry = popover.geometry()
    for width in (54, 78):
        assert quit_button.width() == width
        assert popover.rect().contains(QRect(quit_button.mapTo(popover, QPoint()), quit_button.size()))
        assert popover.geometry() == geometry
        if width == 54:
            quit_button.click()
            qapp.processEvents()
    quit_button.disarm()


def test_ui_r20_narrow_popover_wraps_primary_controls_and_keeps_buttons_reachable(make_app, qapp, monkeypatch):
    app = make_app("ziling", scale_percent=300, ai_enabled=True)
    popover = _open_in_area(app, qapp, monkeypatch, QRect(0, 0, 640, 640), QRect(264, 12, 374, 620))
    random, showcase, speak, chat, voice, subtitles = [
        _inside_viewport(popover, name)
        for name in ("random", "showcase", "speak", "chat", "voice_enabled", "voice_subtitles_enabled")
    ]
    assert random.top() == showcase.top() < speak.top() == chat.top() < voice.top() == subtitles.top()
    assert random.right() < showcase.left() and speak.right() < chat.left()
    assert popover.geometry().right() < 264
    _check_quit(popover, qapp)


def test_ui_r20_short_expanded_popover_stays_inside_area_and_scrolls_to_actions(make_app, qapp, monkeypatch):
    area, body = QRect(0, 0, 800, 800), QRect(118, 18, 564, 550)
    app = make_app("ziling", scale_percent=300, menu_details_enabled=True, ai_enabled=True)
    popover = _open_in_area(app, qapp, monkeypatch, area, body)
    assert popover.geometry().top() > body.bottom()
    assert popover.whisper.expanded and popover.whisper.details_area.isVisible()
    assert popover.whisper.height() == popover.whisper.preferred_height(compact=True)
    assert popover.scroll.verticalScrollBar().maximum() > 0
    for name in ("chat", "voice_enabled", "voice_subtitles_enabled", "dismissPet"):
        popover.scroll.ensureWidgetVisible(button(popover, name), 0, 0)
        qapp.processEvents()
        _inside_viewport(popover, name)
    assert area.contains(popover.geometry())
    _check_quit(popover, qapp)


def test_ui_r20_normal_popover_keeps_primary_controls_in_one_row(make_app, qapp, monkeypatch):
    app = make_app("ziling")
    popover = _open_in_area(app, qapp, monkeypatch, QRect(-1200, -90, 1200, 900), QRect(-640, 75, 140, 180))
    random, showcase, speak, chat, voice = [
        _inside_viewport(popover, name) for name in ("random", "showcase", "speak", "chat", "voice_enabled")
    ]
    assert random.top() == showcase.top() == speak.top() == chat.top() < voice.top()
    assert popover.scroll.verticalScrollBar().value() == 0
