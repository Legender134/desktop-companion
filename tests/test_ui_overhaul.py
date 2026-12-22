"""Focused regression tests for the v3.9.3+ UI overhaul (Batches 1-5)."""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtWidgets import QLabel, QPushButton, QSystemTrayIcon, QWidget

from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.speech_bubble import SpeechBubbleWindow
from shiyi_desktop_pet.tray_controller import TrayController
from shiyi_desktop_pet.ui.theme import contrast, make_theme
from test_ui_surfaces import button, click, library, make_app, quick  # noqa: F401


def test_shared_resource_sampler_reused_and_survives_surface_close(make_app, qtbot):
    app = make_app()
    hub = app.ui.open_hub("display")
    popover = quick(app)
    hud = app.ui.open_resource_hud()

    shared = app.ui.shared_resource_sampler()
    assert hub.page._resource_sampler is shared
    assert popover._resource_sampler is shared
    assert hud._sampler is shared

    popover.close()
    hud.close()
    qtbot.waitUntil(lambda: app.ui.popover is None and app.ui.resource_hud is None)
    # Shared sampler stays alive for DisplayPage and future surfaces.
    assert app.ui.shared_resource_sampler() is shared
    snap = shared.sample(app)
    assert snap.pet_count >= 1


def test_hub_destructive_confirmations_survive_rebuild_and_disarm_on_escape(make_app, qtbot):
    app = make_app()
    hub = app.ui.open_hub("gallery")
    quit_btn = button(hub.rail, "quit")
    assert quit_btn.text() == "退出桌面灵伴"

    quit_btn.click()
    assert hub.arm_store.is_armed("hub_quit")
    assert quit_btn.text() == "再点退出"
    assert quit_btn.property("armed") is True

    # Rebuilding the rail preserves the armed visual state.
    hub._build_rail(tuple((i.instance_id, i.catalog.display_name) for i in app.instances.values()))
    rebuilt_quit = button(hub.rail, "quit")
    assert rebuilt_quit.text() == "再点退出"
    assert rebuilt_quit.property("armed") is True

    # First Escape disarms without closing the Hub.
    qtbot.keyClick(hub, Qt.Key.Key_Escape)
    assert not hub.arm_store.has_armed()
    assert rebuilt_quit.text() == "退出桌面灵伴"
    assert hub.isVisible()


def test_hub_shortcuts_and_responsive_compact_rail(make_app, qtbot, qapp):
    app = make_app()
    hub = app.ui.open_hub("gallery")
    hub.resize(860, 580)
    qapp.processEvents()
    assert hub.rail.width() == 160
    assert hub.nav["full_settings"].text() == "高级调校"

    # Responsive compact rail engages at <= 740px and expands back cleanly.
    hub.resize(700, 480)
    qapp.processEvents()
    assert hub.rail.width() == 64
    assert hub.nav["gallery"].text() == ""
    assert hub.nav["gallery"].accessibleName() == "灵伴馆"

    hub.resize(860, 580)
    qapp.processEvents()
    assert hub.rail.width() == 160
    assert hub.nav["gallery"].text() == "灵伴馆"

    # Ctrl+1..7 page switching works through installed shortcuts.
    hub._shortcuts[2].activated.emit()  # Ctrl+2 -> actions
    assert hub.page_key == "actions"
    hub._shortcuts[6].activated.emit()  # Ctrl+6 -> full_settings
    assert hub.page_key == "full_settings"

    # Esc inside a text input clears focus first instead of immediately closing Hub.
    hub.page.search.setFocus()
    qapp.processEvents()
    assert hub.page.search.hasFocus()
    qtbot.keyClick(hub.page.search, Qt.Key.Key_Escape)
    assert hub.isVisible() and not hub.page.search.hasFocus()

    # Ctrl+W closes Hub cleanly.
    hub._shortcuts[0].activated.emit()
    qtbot.waitUntil(lambda: app.ui.hub is None)


def test_tray_single_click_activates_and_deduplicates_double_click(monkeypatch):
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", lambda: True)
    calls = []
    menu_stub = type("MenuStub", (), {"create_menu": lambda self: None})()
    from PySide6.QtWidgets import QMenu

    tray = TrayController(None, menu_stub, menu=QMenu(), on_activate=lambda: calls.append("activate"))
    try:
        # Windows single-click activates immediately.
        tray._activated(QSystemTrayIcon.ActivationReason.Trigger)
        assert len(calls) == 1
        # Immediate DoubleClick following Trigger is deduplicated.
        tray._activated(QSystemTrayIcon.ActivationReason.DoubleClick)
        assert len(calls) == 1
        # MiddleClick/Context do not activate.
        tray._activated(QSystemTrayIcon.ActivationReason.MiddleClick)
        assert len(calls) == 1
        # Standalone DoubleClick after debounce still activates.
        tray._last_trigger_at = 0.0
        tray._activated(QSystemTrayIcon.ActivationReason.DoubleClick)
        assert len(calls) == 2
    finally:
        tray.hide()


def test_light_mode_accent_fill_contrast_and_hub_status_tones(make_app):
    light_shiyi = make_theme("light", "shiyi", "default")
    assert contrast(light_shiyi.accent, light_shiyi.panel) >= 4.5
    assert contrast(light_shiyi.on_accent, light_shiyi.accent) >= 4.5
    assert contrast(light_shiyi.on_accent_fill, light_shiyi.accent_fill) >= 4.5

    app = make_app()
    hub = app.ui.open_hub("gallery")
    for tone in ("info", "success", "warning", "error"):
        hub.set_status(f"状态：{tone}", tone=tone)
        assert hub.status.property("role") == tone
        assert hub.status.isVisible()


def test_chat_page_empty_state_collapsible_panels_and_unified_save(make_app, qapp):
    app = make_app(ai_enabled=False)
    hub = app.ui.open_hub("chat")
    page = hub.page
    assert page.disabled_banner.isVisible()
    assert not page.conversation_body.isVisible()
    assert page.service_body.isVisible()
    assert not page.persona_body.isVisible()

    page.enabled.setChecked(True)
    page.base_url.setText("https://api.openai.com/v1")
    page.model.setText("gpt-4o-mini")
    page.key.setText("sk-test-unified-key-123456")
    button(page, "chatSaveConfig").click()
    qapp.processEvents()

    assert app.settings.ai_enabled is True
    assert not page.disabled_banner.isVisible()
    assert page.conversation_body.isVisible()
    assert "密钥" in page.provider_status.text()
    assert page.provider_status.property("role") == "success"

    # Reopening chat while enabled starts with service collapsed + summary shown.
    hub.show_page("gallery")
    hub.show_page("chat")
    page2 = hub.page
    assert not page2.service_body.isVisible()
    assert page2.service_summary.isVisible()
    assert "gpt-4o-mini" in page2.service_summary.text()


def test_full_settings_hide_fixed_filter_and_display_collapsible_details(make_app, qapp):
    app = make_app("ziling")
    hub = app.ui.open_hub("full_settings")
    page = hub.page
    total_before = len(page._visible_rows)
    fixed_count = sum(1 for r in page.action_rows if r.weight is None)
    assert fixed_count > 0

    hide_btn = button(page, "tuningHideFixed")
    hide_btn.click()
    qapp.processEvents()
    assert hide_btn.isChecked()
    assert len(page._visible_rows) == total_before - fixed_count
    assert all(r.weight is not None for r in page._visible_rows)

    hub.show_page("display")
    disp = hub.page
    assert not disp._resource_details_box.isVisible()
    toggle = button(disp, "displayResourceDetailsToggle")
    toggle.click()
    qapp.processEvents()
    assert disp._resource_details_box.isVisible()
    assert disp.findChild(QLabel, "displayResDetail").isVisible()


def test_speech_bubble_throttles_stream_updates_and_flushes_immediately(qtbot):
    class Anchor(QWidget):
        def visible_body_global_rect(self):
            return QRectF(160, 240, 80, 100)

    pet = Anchor()
    qtbot.addWidget(pet)
    pet.show()
    bubble = SpeechBubbleWindow(pet)
    bubble.begin_stream()

    # First token renders synchronously so time-to-first-token is zero.
    bubble.update_stream("你好")
    assert bubble.isVisible()
    assert bubble._text == "你好"
    assert not bubble._stream_timer.isActive()

    # Rapid subsequent tokens coalesce into the 33ms throttle timer.
    bubble.update_stream("你好，世界")
    bubble.update_stream("你好，世界！")
    assert bubble._stream_timer.isActive()
    assert bubble._pending_stream_text == "你好，世界！"

    # Ending stream flushes pending text synchronously.
    bubble.end_stream()
    assert not bubble._stream_timer.isActive()
    assert bubble._text == "你好，世界！"
