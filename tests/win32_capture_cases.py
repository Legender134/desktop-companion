"""Real HWND capture cases, launched by test_pet_window on an inactive desktop."""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest


if __name__ == "__main__":
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.CreateDesktopW.argtypes = (
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
    )
    user32.CreateDesktopW.restype = wintypes.HANDLE
    user32.SetThreadDesktop.argtypes = (wintypes.HANDLE,)
    handle = user32.CreateDesktopW("pet-capture-" + uuid4().hex, None, None, 0, 0x01ff, None)
    if not handle or not user32.SetThreadDesktop(handle):
        raise ctypes.WinError(ctypes.get_last_error())
    os.environ["QT_QPA_PLATFORM"] = "windows"
    os.environ["DESKTOP_COMPANION_DCOMP"] = "0"
    sys.exit(pytest.main([str(Path(__file__)), "-q", "-p", "no:cacheprovider", "--basetemp", sys.argv[1]]))


from PySide6.QtCore import QPoint, QPointF, QRectF
from PySide6.QtGui import QCursor, QGuiApplication
from PySide6.QtWidgets import QWidget

from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.pet_window import _get_exstyle
from shiyi_desktop_pet.settings import AppSettings
from test_pet_window import _wide_effect_frame
from test_settings_v11_and_multipet_lifecycle import desktop


WM_CANCELMODE = 0x001f
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
MK_LBUTTON = 1


@pytest.mark.parametrize(
    "gesture", ["click", "drop", "steal", "release-capture", "cancel-mode", "cancel-press",
                "cancel-after-up", "queued-loss"],
)
def test_native_capture(desktop, qtbot, monkeypatch, gesture):
    start, _, _ = desktop
    pet = start(AppSettings()).primary_instance
    window = pet.window
    hwnd = int(window.winId())
    api = ctypes.WinDLL("user32", use_last_error=True)
    api.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    api.GetCapture.restype = wintypes.HWND
    api.SetCapture.restype = wintypes.HWND
    api.SetCapture.argtypes = (wintypes.HWND,)

    def post(message, buttons=0, point=QPoint()):
        dpr = window.devicePixelRatioF()
        coords = (round(point.x() * dpr) & 0xffff) | ((round(point.y() * dpr) & 0xffff) << 16)
        assert api.PostMessageW(hwnd, message, buttons, coords)

    point, effect = QPoint(232, 100), QPoint(40, 100)
    monkeypatch.setattr(pet.catalog, "actor_rect", lambda frame, form: QRectF(frame.body_rect))
    monkeypatch.setattr(QCursor, "pos", lambda: window.mapToGlobal(point))
    window.set_frame(_wide_effect_frame(), 100, preserve_anchor=False)
    assert window.body_hit_test(QPointF(point)) and not window.body_hit_test(QPointF(effect))
    events = []
    clicks, drops = [], []
    window.body_clicked.connect(clicks.append)
    window.body_clicked.connect(lambda _: events.append("click"))
    window.drag_started.connect(lambda: events.append("start"))
    window.drag_finished.connect(drops.append)
    window.drag_finished.connect(lambda _: events.append("drop"))
    window.drag_cancelled.connect(lambda: events.append("cancel"))

    post(WM_LBUTTONDOWN, MK_LBUTTON, point)
    if gesture == "queued-loss":
        # A completed click and the next cancelled press are in one QPA batch.
        second = point + QPoint(48, 0)
        post(WM_LBUTTONUP, point=point)
        post(WM_LBUTTONDOWN, MK_LBUTTON, second)
        post(WM_MOUSEMOVE, MK_LBUTTON, second + QPoint(32, 0))
        post(WM_CANCELMODE)
        qtbot.waitUntil(lambda: bool(clicks))
        assert events == ["click"] and clicks[0].local_pos == pytest.approx(point.toTuple(), abs=0.5)
        assert window._pending_press_offset is None and not api.GetCapture()
        return
    qtbot.waitUntil(lambda: window._pending_press_offset is not None)
    assert api.GetCapture() == hwnd
    if gesture in ("click", "cancel-after-up"):
        post(WM_LBUTTONUP, point=point)  # Qt's ReleaseCapture sends the real WM_CAPTURECHANGED.
        if gesture == "cancel-after-up":
            post(WM_CANCELMODE)
        qtbot.waitUntil(lambda: bool(events))
        assert events == ["click"]
    elif gesture == "cancel-press":
        post(WM_CANCELMODE)
        qtbot.waitUntil(lambda: window._pending_press_offset is None)
        assert not events and not window._single_click_timer.isActive()
    else:
        end = point + QPoint(QGuiApplication.styleHints().startDragDistance() + 4, 0)
        global_end = window.mapToGlobal(end)
        target = (QPointF(global_end) - window._pending_press_offset).toPoint()
        post(WM_MOUSEMOVE, MK_LBUTTON, end)
        qtbot.waitUntil(lambda: pet.behavior.mode is BehaviorMode.DRAGGING)
        monkeypatch.setattr(QCursor, "pos", lambda: window.mapToGlobal(effect))
        window._sync_raster_input()
        assert not _get_exstyle(hwnd, -20) & 0x20  # WS_EX_TRANSPARENT
        if gesture == "drop":
            post(WM_LBUTTONUP, point=window.mapFromGlobal(global_end))
        elif gesture == "steal":
            other = QWidget()
            qtbot.addWidget(other)
            assert api.SetCapture(int(other.winId())) == hwnd
        elif gesture == "release-capture":
            click_through = []
            with monkeypatch.context() as patch:
                presenter = SimpleNamespace(active=True, set_click_through=click_through.append)
                patch.setattr(window, "_dcomp", presenter)
                window._sync_dcomp_click_through()
                assert api.ReleaseCapture()
                assert click_through == [False, True]
        else:
            post(WM_CANCELMODE)  # DefWindowProc also releases capture.
        qtbot.waitUntil(lambda: pet.behavior.mode is not BehaviorMode.DRAGGING)
        assert events == ["start", "drop" if gesture == "drop" else "cancel"]
        if gesture == "drop":
            assert drops == [target]
        qtbot.waitUntil(lambda: bool(_get_exstyle(hwnd, -20) & 0x20))
    assert api.GetCapture() != hwnd
    assert not window._drag_active and window._pending_press_offset is None
