"""Tests for real-time CPU/RAM/VRAM telemetry, Hub live card, Popover bar, and floating HUD."""

import sys

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QLabel, QPushButton

from shiyi_desktop_pet.resource_monitor import (
    ProcessResourceSampler,
    ResourceSnapshot,
    format_backend_label,
    format_compact_summary,
    format_memory_bytes,
)
from test_ui_surfaces import library, make_app, quick  # noqa: F401


def test_format_helpers():
    assert format_memory_bytes(None) == "—"
    assert format_memory_bytes(0) == "0.0 MB"
    assert format_memory_bytes(512 * 1024) == "0.5 MB"
    assert format_memory_bytes(42 * 1024 * 1024) == "42.0 MB"
    assert format_memory_bytes(480 * 1024 * 1024) == "480 MB"
    assert format_memory_bytes(1536 * 1024 * 1024) == "1.50 GB"

    snap_gpu = ResourceSnapshot(
        cpu_percent=1.25,
        ram_working_set_bytes=480 * 1024 * 1024,
        ram_private_bytes=520 * 1024 * 1024,
        vram_dedicated_bytes=12 * 1024 * 1024,
        vram_shared_bytes=2 * 1024 * 1024,
        vram_budget_bytes=12 * 1024 * 1024 * 1024,
        surface_cache_bytes=200 * 1024 * 1024,
        surface_cache_budget_bytes=1280 * 1024 * 1024,
        resident_cache_bytes=150 * 1024 * 1024,
        pet_count=1,
        hardware_count=1,
        raster_count=0,
    )
    assert format_backend_label(snap_gpu) == "GPU 硬件合成 (DComp)"
    assert format_backend_label(snap_gpu, compact=True) == "GPU"
    summary = format_compact_summary(snap_gpu)
    assert "CPU 1.2%" in summary or "CPU 1.3%" in summary
    assert "内存 480 MB" in summary
    assert "显存 12.0 MB" in summary
    assert "GPU" in summary

    snap_mixed = ResourceSnapshot(
        cpu_percent=0.0,
        ram_working_set_bytes=0,
        ram_private_bytes=0,
        vram_dedicated_bytes=None,
        vram_shared_bytes=None,
        vram_budget_bytes=None,
        surface_cache_bytes=0,
        surface_cache_budget_bytes=0,
        resident_cache_bytes=0,
        pet_count=2,
        hardware_count=1,
        raster_count=1,
    )
    assert format_backend_label(snap_mixed) == "混合合成 (DComp + 光栅)"
    assert format_backend_label(snap_mixed, compact=True) == "GPU+CPU"


def test_sampler_reads_live_process_metrics(make_app):
    app = make_app()
    sampler = ProcessResourceSampler()
    try:
        first = sampler.sample(app)
        second = sampler.sample(app)
        assert first.cpu_percent >= 0.0
        assert second.cpu_percent >= 0.0
        assert second.pet_count >= 1
        if sys.platform == "win32":
            assert second.ram_working_set_bytes > 0
            assert second.ram_private_bytes > 0
            assert second.vram_dedicated_bytes is None or second.vram_dedicated_bytes >= 0
        assert second.surface_cache_budget_bytes >= 0
    finally:
        sampler.close()
        # Idempotent close
        sampler.close()


def test_popover_resource_button_toggles_hud_and_stops_timer(make_app, qtbot):
    app = make_app()
    popover = quick(app)
    button = popover.findChild(QPushButton, "resourceMonitor")
    assert button is not None
    assert "CPU " in button.text()
    assert "内存 " in button.text()
    assert "显存 " in button.text()
    assert popover._resource_timer.isActive()
    assert not app.ui.resource_hud_visible

    button.click()
    qtbot.waitUntil(lambda: app.ui.resource_hud_visible)
    hud = app.ui.resource_hud
    assert hud is not None
    assert hud._timer.isActive()
    assert button.isChecked()

    # Clicking again closes HUD cleanly
    button.click()
    qtbot.waitUntil(lambda: app.ui.resource_hud is None)
    assert not app.ui.resource_hud_visible
    assert not button.isChecked()

    popover.close()
    qtbot.waitUntil(lambda: app.ui.popover is None)
    assert not popover._resource_timer.isActive()


def test_display_page_resource_card_and_hud_sync(make_app, qtbot):
    app = make_app()
    hub = app.ui.open_hub("display")
    qtbot.waitUntil(hub.isVisible)
    page = hub.page
    assert page.findChild(QLabel, "displayResCpu") is not None
    assert page.findChild(QLabel, "displayResVram") is not None
    assert page.findChild(QLabel, "displayResRam") is not None
    assert page.findChild(QLabel, "displayResCache") is not None
    detail = page.findChild(QLabel, "displayResDetail")
    assert detail is not None and "渲染模式：" in detail.text()
    assert page._resource_timer.isActive()

    toggle = page.findChild(QPushButton, "toggleResourceHud")
    assert toggle is not None and not toggle.isChecked()
    toggle.click()
    qtbot.waitUntil(lambda: app.ui.resource_hud_visible)
    assert toggle.isChecked()

    # Closing the HUD unchecks the Hub button automatically
    app.ui.resource_hud.close()
    qtbot.waitUntil(lambda: app.ui.resource_hud is None)
    assert not toggle.isChecked()

    hub.hide()
    assert not page._resource_timer.isActive()
    hub.close()


def test_resource_hud_is_draggable(make_app, qtbot):
    app = make_app()
    hud = app.ui.open_resource_hud()
    qtbot.waitUntil(hud.isVisible)
    start_pos = hud.pos()
    local_center = hud.rect().center()
    press_global = hud.mapToGlobal(local_center)
    move_global = press_global + QPoint(-60, 40)

    hud.mousePressEvent(QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(local_center),
        QPointF(press_global),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    ))
    hud.mouseMoveEvent(QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(local_center),
        QPointF(move_global),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    ))
    hud.mouseReleaseEvent(QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        QPointF(local_center),
        QPointF(move_global),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    ))

    assert hud.pos() != start_pos
    hud.close()
    qtbot.waitUntil(lambda: app.ui.resource_hud is None)
