"""Tests for Windows DirectComposition + D3D11 GPU transparent presentation backend."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPaintEvent, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from shiyi_desktop_pet import pet_window as pet_window_module
from shiyi_desktop_pet._dcomp_presenter import DCompPresenter
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.models import RenderedFrame
from shiyi_desktop_pet.pet_window import PetWindow


def _is_windows_gui() -> bool:
    return sys.platform == "win32" and QGuiApplication.platformName() == "windows"


def _asymmetric_frame(
    width: int = 200,
    height: int = 200,
    *,
    mirrored: bool = False,
    pixel_ratio: float = 1.0,
    native_size: tuple[int, int] | None = None,
) -> RenderedFrame:
    image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor(0, 0, 0, 0))
    painter = QPainter(image)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
    painter.fillRect(20, 40, 60, 120, QColor(240, 30, 30, 255))
    painter.end()
    return RenderedFrame(
        image=image,
        body_image=image,
        body_rect=QRect(0, 0, native_size[0] if native_size else width, native_size[1] if native_size else height),
        anchor=QPoint((native_size[0] if native_size else width) // 2, native_size[1] if native_size else height),
        identity=("dcomp-test", width, height, mirrored),
        pixel_ratio=pixel_ratio,
        native_size=native_size,
        mirrored=mirrored,
    )


@pytest.mark.parametrize("width", [1, 3, 4, 11, 128, 673])
def test_mirrored_strip_keeps_source_pixels_and_ignores_padding(monkeypatch, width):
    from shiyi_desktop_pet import _dcomp_presenter as dc

    presenter = object.__new__(DCompPresenter)
    pitch = (width + 3) * 4
    native_export = dc._mirror_bgra
    for height in (5, 11):
        source = bytes((i * 53 + height) % 256 for i in range(pitch * height))
        img = QImage(source, width, height, pitch, QImage.Format.Format_ARGB32_Premultiplied)
        for native in (native_export, None):
            monkeypatch.setattr(dc, "_mirror_bgra", native)
            actual = presenter.mirrored_strip(img)
            assert actual.size() == img.size()
            for y in range(height):
                for x in range(width):
                    assert actual.pixel(x, y) == img.pixel(width - x - 1, y)
            assert bytes(img.constBits()) == source


def test_canonical_strip_does_not_flip_the_video_visual_or_change_hits(qtbot):
    from dataclasses import replace

    window = PetWindow(AnimationCatalog.load_default(), use_window_mask=False)
    qtbot.addWidget(window)
    window.set_frame(_asymmetric_frame(), 100)
    window.show()
    qtbot.waitUntil(lambda: window.frame_presented)
    presented = []
    real = object.__new__(DCompPresenter)

    def present(image, *, mirrored):
        presented.append((image.copy(), mirrored))
        return True

    window._dcomp = SimpleNamespace(
        active=True, present=present, mirrored_strip=real.mirrored_strip, close=lambda: None, hide=lambda: None,
    )
    for rev in (True, False, True):
        current = replace(_asymmetric_frame(mirrored=rev), canonical_x_flipped=rev)
        with window.presentation_tick():
            window.set_frame(current, 100)
        image, transformed = presented[-1]
        assert not transformed and window.frame_presented
        source = window._scaled_image
        assert image == (source.flipped(Qt.Orientation.Horizontal) if rev else source)
        assert window.current_frame.mirrored is rev
        assert window.body_hit_test(QPointF(150, 100)) is rev
        assert window.body_hit_test(QPointF(50, 100)) is not rev
    window.close()


@pytest.mark.parametrize("resident", [True, False])
def test_retire_takes_pixels_only_after_releasing_private_claims(monkeypatch, resident):
    from shiyi_desktop_pet import _dcomp_presenter as backend
    from shiyi_desktop_pet.async_preloader import SurfaceCache, collect_retired_images, defer_image_disposal

    cache = SurfaceCache()
    retired, visible = object(), object()
    frame = _asymmetric_frame()
    mask = frame.image.createAlphaMask()
    tag = object()
    other = _asymmetric_frame()
    for key in range(18):
        assert cache.put(key, 100, 1., frame.image, frame=frame, mask=mask, owner=retired,
                         tag=tag, resident=resident)
    for owner in (retired, visible):
        assert cache.put("shared", 100, 1., other.image, frame=other, owner=owner, resident=resident)
    with defer_image_disposal():
        images = collect_retired_images(lambda: cache.release_owner(retired))
        assert cache.owner_stats(retired) == (0, 0) and cache.owner_stats(visible)[0] == 1
        assert len(images) >= 18 and all(image is frame.image or image is mask for image in images)
        assert any(image is mask for image in images)
        assert collect_retired_images(lambda: cache.release_owner(retired)) == []
    assert cache.contains_ready("shared", 100, 1.)
    assert not cache.contains_ready(17, 100, 1.)
    batches = []
    monkeypatch.setattr(backend, "time", SimpleNamespace(sleep=lambda _: batches.append(len(images))))
    backend._release_devices([], images=images)
    assert not images and batches and all(0 < a - b <= 8 for a, b in zip(batches, batches[1:]))
    assert cache.contains_ready("shared", 100, 1.)
    cache.release_owner(visible)
    assert not cache.bytes_used


@pytest.mark.parametrize("status", [0, 1, -2147417850, None])
def test_graphics_worker_balances_only_its_own_com_initialization(monkeypatch, status):
    from shiyi_desktop_pet import _dcomp_presenter as backend, _video_native as native

    events = []
    ole = Mock()
    ole.CoInitializeEx.side_effect = lambda pointer, flags: events.append(("init", pointer, flags)) or status
    ole.CoUninitialize.side_effect = lambda: events.append("done")
    monkeypatch.setattr(backend, "sys", Mock(platform="win32"))
    monkeypatch.setattr(native, "load_library", Mock(
        return_value=ole, side_effect=OSError("unavailable") if status is None else None,
    ))
    monkeypatch.setattr(backend, "_com_release", lambda ptr: events.append(ptr.value), raising=False)
    backend._release_devices([ctypes.c_void_p(82), ctypes.c_void_p(23)], worker=True)
    assert events == ([("init", None, 0)] if status is not None else []) + [82, 23] + (
        ["done"] if status in (0, 1) else []
    )


@pytest.mark.parametrize("outcome", ["worker", "thread unavailable", "close failed", "no multithread"])
def test_retire_closes_the_window_on_its_owner_and_pins_only_the_devices(monkeypatch, outcome):
    from threading import current_thread

    from shiyi_desktop_pet import _dcomp_presenter as backend

    presenter = object.__new__(DCompPresenter)
    presenter._closed = False
    presenter._multithread = outcome != "no multithread"
    presenter._dcomp_dev, presenter._dev = ctypes.c_void_p(82), ctypes.c_void_p(23)
    owner = current_thread()
    events = []

    def addref(ptr, slot, *args):
        assert current_thread() is owner and slot == 1
        events.append(("pin", ptr.value))

    def close():
        assert current_thread() is owner
        events.append(("close", None))
        presenter._closed = True
        presenter._dcomp_dev.value = presenter._dev.value = None
        if outcome == "close failed":
            raise OSError("close")

    def release(device):
        events.append(("owner" if current_thread() is owner else "worker", device.value))
        device.value = None

    monkeypatch.setattr(backend, "_com_call", addref, raising=False)
    monkeypatch.setattr(backend, "_com_release", release, raising=False)
    monkeypatch.setattr(presenter, "close", close)
    if outcome == "thread unavailable":
        thread = Mock()
        thread.return_value.start.side_effect = RuntimeError("thread unavailable")
        monkeypatch.setattr(backend, "Thread", thread)
    if outcome == "close failed":
        with pytest.raises(OSError, match="close"):
            presenter.retire()
    else:
        worker = presenter.retire()
        if outcome == "worker":
            worker.join(2)
            assert not worker.is_alive()
        else:
            assert worker is None
    assert presenter.retire() is None
    if outcome == "no multithread":
        assert events == [("close", None)]
    else:
        task = "worker" if outcome == "worker" else "owner"
        assert events == [("pin", 82), ("pin", 23), ("close", None), (task, 82), (task, 23)]


@pytest.mark.parametrize("native", [True, False])
def test_close_retires_exclusive_pixels_with_the_presenter_on_both_paths(qtbot, monkeypatch, native):
    from shiyi_desktop_pet.async_preloader import SurfaceCache

    window = PetWindow(AnimationCatalog.load_default())
    qtbot.addWidget(window)
    cache = SurfaceCache()
    owner = object()
    frame = _asymmetric_frame()
    assert cache.put(0, 100, 1., frame.image, frame=frame, owner=owner)
    received = []
    worker = Mock()
    worker.is_alive.return_value = False

    class Presenter:
        active = True

        def retire(self, images):
            received.append((cache.owner_stats(owner), images))
            return worker

    monkeypatch.setattr(window, "_clear_surface_cache", lambda: cache.release_owner(owner))
    window._dcomp = Presenter()
    if native:
        assert window.close()
    else:
        window.begin_close()
        window.release_render_buffers()
    assert window._dcomp is None and window._graphics_retirement is worker
    assert len(received) == 1 and received[0][0] == (0, 0)
    assert any(image is frame.image for image in received[0][1])
    assert window.wait_for_video_workers()
    worker.join.assert_called_once()


def test_graphics_release_remains_reachable_until_the_retirement_retry(qtbot, monkeypatch):
    window = PetWindow(AnimationCatalog.load_default())
    qtbot.addWidget(window)
    worker = window._graphics_retirement = Mock()
    monkeypatch.setattr(pet_window_module, "monotonic", lambda: 50.)
    worker.is_alive.return_value = True
    assert not window.wait_for_video_workers(deadline=49.)
    worker.join.assert_called_once_with(0.)
    assert window._graphics_retirement is worker
    worker.is_alive.return_value = False
    assert window.wait_for_video_workers(deadline=50.25)
    worker.join.assert_called_with(.25)
    assert window._graphics_retirement is None


def test_dcomp_stays_inactive_for_hidden_masked_and_offscreen_windows(qtbot):
    catalog = AnimationCatalog.load_default()

    # Masked window (default unit-test mode) never activates DComp even when shown.
    masked = PetWindow(catalog, use_window_mask=True, enable_dcomp=True)
    qtbot.addWidget(masked)
    masked.set_frame(_asymmetric_frame(), 100, preserve_anchor=False)
    masked.show()
    QApplication.processEvents()
    assert not masked.hardware_accelerated
    masked.close()

    # Hidden unmasked window never activates DComp before show().
    hidden = PetWindow(catalog, use_window_mask=False, enable_dcomp=True)
    qtbot.addWidget(hidden)
    hidden.set_frame(_asymmetric_frame(), 100, preserve_anchor=False)
    assert not hidden.hardware_accelerated
    hidden.close()

    # WA_DontShowOnScreen suppresses DComp activation.
    no_screen = PetWindow(catalog, use_window_mask=False, enable_dcomp=True)
    qtbot.addWidget(no_screen)
    no_screen.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    no_screen.set_frame(_asymmetric_frame(), 100, preserve_anchor=False)
    no_screen.show()
    QApplication.processEvents()
    assert not no_screen.hardware_accelerated
    no_screen.close()


def test_unmasked_window_uses_qt_painter_by_default(qtbot):
    disabled = PetWindow(AnimationCatalog.load_default(), use_window_mask=False)
    qtbot.addWidget(disabled)
    disabled.set_frame(_asymmetric_frame(), 100, preserve_anchor=False)
    disabled.show()
    QApplication.processEvents()
    assert not disabled._enable_dcomp
    assert not disabled.hardware_accelerated
    assert not disabled.testAttribute(Qt.WidgetAttribute.WA_PaintOnScreen)
    disabled.close()


@pytest.mark.parametrize("hardware_succeeds", [True, False])
def test_frame_is_confirmed_by_hardware_success_or_raster_paint(qtbot, hardware_succeeds):
    window = PetWindow(AnimationCatalog.load_default(), use_window_mask=False)
    qtbot.addWidget(window)
    window.set_frame(_asymmetric_frame(), 100)
    window.show()
    qtbot.waitUntil(lambda: window.frame_presented)
    requests = []
    confirmed = []

    def present(image, *, mirrored):
        requests.append((mirrored, window.frame_presented))
        return hardware_succeeds

    # Keep the real Qt backing store and substitute only the GPU driver's result.
    window._dcomp = SimpleNamespace(active=True, present=present, close=lambda: None, hide=lambda: None)
    with window.presentation_tick():
        window.set_frame(_asymmetric_frame(mirrored=True), 100)
        window.after_frame_presented(lambda: confirmed.append(window.presentation_backend))
        assert not window.frame_presented and not confirmed
    assert requests == [(True, False)]
    if hardware_succeeds:
        assert window.frame_presented and confirmed == ["dcomp"]
    else:
        assert not window.frame_presented and not confirmed
        qtbot.waitUntil(lambda: window.frame_presented)
        assert confirmed == ["raster"]
    window.close()


def test_dcomp_init_failure_falls_back_silently_to_cpu_painter(qtbot, monkeypatch):
    catalog = AnimationCatalog.load_default()
    calls = []

    def boom(hwnd):
        calls.append(hwnd)
        raise OSError("simulated driver unavailable")

    monkeypatch.setattr(pet_window_module, "DCompPresenter", boom)
    window = PetWindow(catalog, use_window_mask=False, enable_dcomp=True)
    qtbot.addWidget(window)
    window.set_frame(_asymmetric_frame(), 100, preserve_anchor=False)
    window.show()
    QApplication.processEvents()
    assert not window.hardware_accelerated
    assert not window.testAttribute(Qt.WidgetAttribute.WA_PaintOnScreen)
    if _is_windows_gui():
        assert len(calls) == 1
        # Subsequent frames do not retry permanently failed init.
        window.set_frame(_asymmetric_frame(mirrored=True), 100, preserve_anchor=False)
        assert len(calls) == 1
    window.close()


def test_dcomp_present_failure_falls_back_to_cpu_painter(qtbot, monkeypatch):
    catalog = AnimationCatalog.load_default()
    closed = []

    class FailingPresenter:
        def __init__(self, hwnd):
            self.active = True

        def sync_geometry(self, *, visible=True, force_zorder=False):
            return 200, 200

        def set_click_through(self, flag):
            pass

        def repair_zorder(self):
            pass

        def hide(self):
            pass

        def present(self, image, *, mirrored=False, target_size=None):
            return False

        def close(self):
            self.active = False
            closed.append(True)

    monkeypatch.setattr(pet_window_module, "DCompPresenter", FailingPresenter)
    window = PetWindow(catalog, use_window_mask=False, enable_dcomp=True)
    qtbot.addWidget(window)
    window.set_frame(_asymmetric_frame(), 100, preserve_anchor=False)
    window.show()
    QApplication.processEvents()
    if _is_windows_gui():
        assert not window.hardware_accelerated
        assert closed == [True]
        assert not window.testAttribute(Qt.WidgetAttribute.WA_PaintOnScreen)
    window.close()


def test_dcomp_geometry_retries_failed_win32_call_without_polling_zorder(monkeypatch):
    from shiyi_desktop_pet import _dcomp_presenter as mod

    moves = []
    zorder_checks = []
    current_rect = (22, 33, 190, 220)
    previous_rect = (11, 33, 190, 220)

    def set_window_pos(*args):
        moves.append(args)
        return len(moves) > 1

    def get_window(hwnd, relation):
        zorder_checks.append((hwnd, relation))
        return 3

    presenter = object.__new__(DCompPresenter)
    presenter._api = SimpleNamespace(
        user32=SimpleNamespace(SetWindowPos=set_window_pos, GetWindow=get_window)
    )
    presenter._closed = False
    presenter._visible = True
    presenter._pet_hwnd = 1
    presenter._visual_hwnd = 2
    presenter._last_rect = previous_rect
    monkeypatch.setattr(presenter, "_pet_physical_rect", lambda: current_rect)

    assert mod._DCOMP_BORDER_SOFT == 0
    assert presenter.sync_geometry() == (190, 220)
    assert presenter._last_rect == previous_rect
    assert presenter.sync_geometry() == (190, 220)
    assert presenter._last_rect == current_rect
    assert presenter.sync_geometry() == (190, 220)
    assert len(moves) == 2
    assert zorder_checks == []

    presenter.repair_zorder()
    assert zorder_checks == [(1, mod._GW_HWNDNEXT)]
    assert len(moves) == 3 and not moves[-1][-1] & mod._SWP_NOZORDER


@pytest.mark.parametrize("dpr", [1.0, 1.25, 1.5, 1.75, 2.0])
def test_negative_screen_relative_offsets_follow_qt_rounding(qtbot, monkeypatch, dpr):
    window = PetWindow(AnimationCatalog.load_default(), use_window_mask=False)
    qtbot.addWidget(window)
    base = QPoint(-1919, 137)
    screen = SimpleNamespace(geometry=lambda: QRect(base.x(), base.y(), 1920, 1080))
    monkeypatch.setattr(window, "screen", lambda: screen)
    monkeypatch.setattr(window, "devicePixelRatioF", lambda: dpr)
    presenter = Mock(active=True)
    monkeypatch.setattr(window, "_dcomp", presenter)
    geometry = QRect(0, 0, 200, 200)
    monkeypatch.setattr(window, "_frame_geometry", lambda: geometry)

    def visual(x):
        exact = QPointF(x, x)
        logical = QPoint(round(x), round(x))
        geometry.moveTopLeft(base + logical)
        window._exact_origin = QPointF(base) + exact
        window._update_physical_offset()
        offset = QPoint(*presenter.set_physical_offset.call_args.args)
        if exact == QPointF(logical):
            assert offset == QPoint()
        native = logical * dpr
        assert native + offset == (exact * dpr).toPoint()
        return (native + offset).x()

    positions = [visual(x) for x in range(-12, 1)]
    assert all(a < b for a, b in zip(positions, positions[1:]))
    pixels = [visual(i / dpr) for i in range(-12, 1)]
    assert pixels == list(range(-12, 1))
    crossing = [visual(-1.6), visual(-1.4)]
    assert crossing[0] <= crossing[1]
    if dpr == 1.5:
        assert crossing == [-2, -2]


@pytest.mark.parametrize("screen_x", [0, -1919])
def test_fractional_flight_moves_visual_in_physical_pixels(qtbot, monkeypatch, screen_x):
    window = PetWindow(AnimationCatalog.load_default(), use_window_mask=False)
    qtbot.addWidget(window)
    window.set_frame(_asymmetric_frame(), 100)
    window.show()
    monkeypatch.setattr(window, "devicePixelRatioF", lambda: 1.75)
    screen = SimpleNamespace(geometry=lambda: QRect(screen_x, 0, 1920, 1080))
    monkeypatch.setattr(window, "screen", lambda: screen)
    moves = []

    def get_rect(hwnd, ptr):
        rect = ctypes.cast(ptr, ctypes.POINTER(wintypes.RECT)).contents
        native = QPoint(window.x() - screen_x, window.y()) * 1.75
        rect.left, rect.top = screen_x + native.x(), native.y()
        rect.right, rect.bottom = rect.left + 350, rect.top + 350
        return True

    def set_pos(hwnd, after, x, y, width, height, flags):
        moves.append((x - screen_x, y, width, height))
        return True

    presenter = object.__new__(DCompPresenter)
    presenter._api = SimpleNamespace(user32=SimpleNamespace(GetWindowRect=get_rect, SetWindowPos=set_pos))
    presenter._closed, presenter._visible = False, True
    presenter._pet_hwnd, presenter._visual_hwnd = 1, 2
    presenter._dcomp_dev = ctypes.c_void_p(3)
    presenter._physical_offset, presenter._last_rect = (0, 0), None
    presenter.hide = presenter.close = lambda: None
    monkeypatch.setattr(window, "_dcomp", presenter)
    monkeypatch.setattr(window, "_dcomp_hwnd", 1)

    for x in (100.0, 100.75, 101.5, 102.25, 103.0):
        with window.presentation_tick():
            window.move_pet(QPointF(screen_x + x, 100))
    assert moves == [(x, 175, 350, 350) for x in (175, 176, 178, 179, 180)]
    assert not presenter.set_physical_offset(0, 0)
    # These two samples have identical logical geometry even outside a tick.
    window.move_pet(QPointF(screen_x + 101, 101))
    window.move_pet(QPointF(screen_x + 100.75, 100.75))
    assert moves[-2:] == [(177, 177, 350, 350), (176, 176, 350, 350)]
    assert presenter._physical_offset == (-1, -1)
    window.snap_motion_origin()
    assert moves[-1] == (177, 177, 350, 350)
    assert presenter._physical_offset == (0, 0)
    for reset in (lambda: window.move_anchor(window.global_anchor()), lambda: window.move(50, 50),
                  window._clear_drag_state, window.hide):
        window.move_pet(QPointF(screen_x + 100.75, 100))
        assert presenter._physical_offset == (-1, 0)
        window._drag_active = reset == window._clear_drag_state
        reset()
        assert window._exact_origin is None and presenter._physical_offset == (0, 0)


def test_dcomp_live_lifecycle_mirror_resize_and_clickthrough(qtbot):
    if not _is_windows_gui():
        pytest.skip("Windows GUI DirectComposition test")
    catalog = AnimationCatalog.load_default()

    # Background window directly behind PetWindow to verify real Win32 WindowFromPoint click-through.
    bg = QWidget()
    bg.setWindowFlags(
        Qt.WindowType.FramelessWindowHint
        | Qt.WindowType.Tool
        | Qt.WindowType.WindowStaysOnTopHint
    )
    bg.setGeometry(180, 180, 360, 360)
    bg.show()
    QApplication.processEvents()
    bg_hwnd = int(bg.winId())

    window = PetWindow(catalog, use_window_mask=False, enable_dcomp=True)
    qtbot.addWidget(window)
    frame = _asymmetric_frame(200, 200, mirrored=False)
    window.move(220, 220)
    window.set_frame(frame, 100, preserve_anchor=False)
    window.show()
    window.raise_()
    QApplication.processEvents()

    try:
        assert window.hardware_accelerated
        assert window._dcomp is not None
        assert window._dcomp.visual_hwnd != 0

        # Verify visual_hwnd geometry matches pet_hwnd physical rect.
        user32 = ctypes.WinDLL("user32")
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.WindowFromPoint.argtypes = [wintypes.POINT]
        user32.WindowFromPoint.restype = wintypes.HWND

        pet_rect = wintypes.RECT()
        vis_rect = wintypes.RECT()
        assert user32.GetWindowRect(int(window.winId()), ctypes.byref(pet_rect))
        assert user32.GetWindowRect(window._dcomp.visual_hwnd, ctypes.byref(vis_rect))
        assert (pet_rect.left, pet_rect.top, pet_rect.right, pet_rect.bottom) == (
            vis_rect.left, vis_rect.top, vis_rect.right, vis_rect.bottom
        )

        # Verify click-through toggles cross-window WindowFromPoint cleanly.
        center = wintypes.POINT((pet_rect.left + pet_rect.right) // 2, (pet_rect.top + pet_rect.bottom) // 2)
        window._dcomp.set_click_through(True)
        assert user32.WindowFromPoint(center) == bg_hwnd
        window._dcomp.set_click_through(False)
        assert user32.WindowFromPoint(center) == int(window.winId())

        # Present mirrored and resized frames via presentation_tick.
        mirrored = _asymmetric_frame(200, 200, mirrored=True)
        with window.presentation_tick():
            window.set_frame(mirrored, 150, preserve_anchor=True)
        QApplication.processEvents()
        assert window.hardware_accelerated
        assert window._dcomp._last_matrix is not None
        assert window._dcomp._last_matrix[0] < 0  # Negative horizontal scale = GPU mirror

        # Move window and confirm visual_hwnd follows.
        window.move(260, 240)
        QApplication.processEvents()
        assert user32.GetWindowRect(int(window.winId()), ctypes.byref(pet_rect))
        assert user32.GetWindowRect(window._dcomp.visual_hwnd, ctypes.byref(vis_rect))
        assert (pet_rect.left, pet_rect.top) == (vis_rect.left, vis_rect.top)

        # Release buffers tears down DComp cleanly and restores pet_hwnd.
        window.release_render_buffers()
        assert not window.hardware_accelerated
        assert not window.testAttribute(Qt.WidgetAttribute.WA_PaintOnScreen)
    finally:
        window.close()
        bg.close()


def test_dcomp_skips_cpu_upscaling_when_hardware_accelerated(qtbot):
    if not _is_windows_gui():
        pytest.skip("Windows GUI DirectComposition test")
    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog, use_window_mask=False, enable_dcomp=True)
    qtbot.addWidget(window)
    # 100x100 native image at 300% scale -> logical 300x300, physical >= 300x300 (> 100x100 native).
    frame = _asymmetric_frame(100, 100, pixel_ratio=1.0)
    window.move(100, 100)
    window.set_frame(frame, 100, preserve_anchor=False)
    window.show()
    QApplication.processEvents()
    try:
        assert window.hardware_accelerated
        window.set_frame(frame, 300, preserve_anchor=False)
        # Stored surface stays capped at native 100x100 while GPU scales to physical window size.
        assert (window._scaled_image.width(), window._scaled_image.height()) == (100, 100)
        assert (window.width(), window.height()) == (300, 300)
    finally:
        window.close()


def test_dcomp_device_removed_recovers_on_next_attempt(qtbot, monkeypatch):
    if not _is_windows_gui():
        pytest.skip("Windows GUI DirectComposition test")
    from shiyi_desktop_pet import _dcomp_presenter as mod

    window = PetWindow(AnimationCatalog.load_default(), use_window_mask=False, enable_dcomp=True)
    qtbot.addWidget(window)
    window.set_frame(_asymmetric_frame(64, 64), 100, preserve_anchor=False)
    window.show()
    QApplication.processEvents()
    try:
        assert window.hardware_accelerated
        presenter = window._dcomp
        assert presenter is not None

        orig_com_call = mod._com_call
        injected = [False]

        def flaky_com_call(ptr, index, restype, argtypes, *args):
            # Inject DXGI_ERROR_DEVICE_REMOVED once on IDXGISwapChain::Present (index 8).
            if not injected[0] and ptr is presenter._swapchain and index == 8:
                injected[0] = True
                return -0x7785FFFB  # 0x887A0005 as signed 32-bit HRESULT
            return orig_com_call(ptr, index, restype, argtypes, *args)

        monkeypatch.setattr(mod, "_com_call", flaky_com_call)
        img = QImage(64, 64, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(QColor(10, 20, 30, 255))
        assert presenter.present(img)
        assert injected[0]
        assert presenter.active
    finally:
        window.close()


def test_dcomp_presentation_tick_suppresses_duplicate_move_sync(qtbot, monkeypatch):
    if not _is_windows_gui():
        pytest.skip("Windows GUI DirectComposition test")
    catalog = AnimationCatalog.load_default()
    sync_calls = []
    present_calls = []

    class CountingPresenter:
        def __init__(self, hwnd):
            self.active = True
            self.visual_hwnd = hwnd

        def sync_geometry(self, *, visible=True, force_zorder=False):
            sync_calls.append((visible, force_zorder))
            return 200, 200

        def set_click_through(self, flag):
            pass

        def repair_zorder(self):
            pass

        def hide(self):
            pass

        def present(self, image, *, mirrored=False, target_size=None):
            present_calls.append(mirrored)
            return True

        def close(self):
            self.active = False

    monkeypatch.setattr(pet_window_module, "DCompPresenter", CountingPresenter)
    window = PetWindow(catalog, use_window_mask=False, enable_dcomp=True)
    qtbot.addWidget(window)
    frame1 = _asymmetric_frame(200, 200, mirrored=False)
    frame2 = _asymmetric_frame(200, 200, mirrored=True)
    window.move(100, 100)
    window.set_frame(frame1, 100, preserve_anchor=False)
    window.show()
    QApplication.processEvents()

    sync_calls.clear()
    present_calls.clear()
    with window.presentation_tick():
        window.set_frame(frame2, 125, preserve_anchor=False)
        window.move_pet(window.pet_position() + QPoint(8, 0))
    QApplication.processEvents()
    window.paintEvent(QPaintEvent(window.rect()))

    # Geometry is presented once after the tick, including when Windows sends a paint event.
    assert sync_calls == []
    assert present_calls == [True]
    window.close()


def test_dcomp_zorder_follows_raise_and_recovers_from_drift(qtbot):
    if not _is_windows_gui():
        pytest.skip("Windows GUI DirectComposition test")
    catalog = AnimationCatalog.load_default()
    other = QWidget()
    other.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
    other.setGeometry(180, 180, 300, 300)
    other.show()

    window = PetWindow(catalog, use_window_mask=False, enable_dcomp=True)
    qtbot.addWidget(window)
    window.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, False)
    window.move(200, 200)
    frame = _asymmetric_frame(160, 160)
    window.set_frame(frame, 100, preserve_anchor=False)
    window.show()
    QApplication.processEvents()

    user32 = ctypes.WinDLL("user32")
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    GW_HWNDNEXT = 2

    try:
        assert window.hardware_accelerated
        assert window._dcomp is not None
        pet_hwnd = int(window.winId())
        vis_hwnd = window._dcomp.visual_hwnd

        # Cover the pet with another window, then raise_() the pet -> visual_hwnd must follow immediately!
        other.raise_()
        QApplication.processEvents()
        window.raise_()
        QApplication.processEvents()
        assert user32.GetWindow(pet_hwnd, GW_HWNDNEXT) == vis_hwnd

        # Simulate external OS z-order drift. The coarse hover timer repairs it.
        user32.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, wintypes.UINT,
        ]
        user32.SetWindowPos(int(other.winId()), pet_hwnd, 0, 0, 0, 0, 0x0013)  # NOMOVE|NOSIZE|NOACTIVATE
        assert user32.GetWindow(pet_hwnd, GW_HWNDNEXT) == int(other.winId())
        window.set_frame(_asymmetric_frame(160, 160, mirrored=True), 100, preserve_anchor=False)
        qtbot.waitUntil(lambda: user32.GetWindow(pet_hwnd, GW_HWNDNEXT) == vis_hwnd)
    finally:
        window.close()
        other.close()


def test_pet_instance_dcomp_default_and_env_overrides(monkeypatch):
    from shiyi_desktop_pet import pet_instance

    monkeypatch.setattr(pet_instance.sys, "platform", "win32")
    monkeypatch.setattr(
        pet_instance.ctypes, "WinDLL",
        lambda name: SimpleNamespace(GetSystemMetrics=lambda metric: 0),
    )
    monkeypatch.delenv("DESKTOP_COMPANION_DCOMP", raising=False)
    assert pet_instance._dcomp_enabled() is True

    for disabled in ("0", "false", "OFF", "no"):
        monkeypatch.setenv("DESKTOP_COMPANION_DCOMP", disabled)
        assert pet_instance._dcomp_enabled() is False

    monkeypatch.setattr(
        pet_instance.ctypes, "WinDLL",
        lambda name: SimpleNamespace(GetSystemMetrics=lambda metric: 1),
    )
    monkeypatch.delenv("DESKTOP_COMPANION_DCOMP", raising=False)
    assert pet_instance._dcomp_enabled() is False

    monkeypatch.setenv("DESKTOP_COMPANION_DCOMP", "1")
    assert pet_instance._dcomp_enabled() is True

    monkeypatch.setattr(pet_instance.sys, "platform", "linux")
    assert pet_instance._dcomp_enabled() is False


def test_dcomp_repair_zorder_never_resizes_or_moves_visual(monkeypatch):
    from shiyi_desktop_pet import _dcomp_presenter as mod

    calls = []
    presenter = object.__new__(DCompPresenter)
    presenter._api = SimpleNamespace(
        user32=SimpleNamespace(
            SetWindowPos=lambda *args: calls.append(args) or True,
            GetWindow=lambda hwnd, relation: 999,
        )
    )
    presenter._closed = False
    presenter._visible = True
    presenter._pet_hwnd = 1
    presenter._visual_hwnd = 2
    presenter._last_rect = (10, 20, 100, 120)
    presenter._retired_visuals = []
    monkeypatch.setattr(presenter, "sync_geometry", lambda **kw: (_ for _ in ()).throw(AssertionError("must not call sync_geometry")))

    presenter.repair_zorder()
    assert len(calls) == 1
    hwnd, after, x, y, w, h, flags = calls[0]
    assert (hwnd, after, x, y, w, h) == (2, 1, 0, 0, 0, 0)
    assert flags & mod._SWP_NOMOVE
    assert flags & mod._SWP_NOSIZE
    assert not (flags & mod._SWP_NOZORDER)


def test_dcomp_atomic_geometry_swap_never_moves_old_visual_and_drains_retired(qtbot):
    if not _is_windows_gui():
        pytest.skip("Windows GUI DirectComposition test")
    from shiyi_desktop_pet import _dcomp_presenter as mod

    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog, use_window_mask=False, enable_dcomp=True)
    qtbot.addWidget(window)
    idle_frame = _asymmetric_frame(160, 200, pixel_ratio=1.0)
    wide_frame = _asymmetric_frame(480, 300, pixel_ratio=1.0)
    window.set_frame(idle_frame, 100, preserve_anchor=False)
    window.move(400, 260)
    window.show()
    QApplication.processEvents()

    api = mod._Win32Api.get()
    orig_swp = api.user32.SetWindowPos
    swp_calls: list[tuple[int, int]] = []

    def traced_swp(hwnd, after, x, y, w, h, flags):
        swp_calls.append((int(hwnd), int(window._dcomp._visual_hwnd if window._dcomp else 0)))
        return orig_swp(hwnd, after, x, y, w, h, flags)

    try:
        assert window.hardware_accelerated and window._dcomp is not None
        anchor_before = window.global_anchor()
        hwnds = [window._dcomp.visual_hwnd]
        api.user32.SetWindowPos = traced_swp

        for target_frame in (wide_frame, idle_frame, wide_frame, idle_frame):
            old_hwnd = window._dcomp.visual_hwnd
            swp_calls.clear()
            with window.presentation_tick():
                window.set_frame(target_frame, 100, preserve_anchor=True)
            new_hwnd = window._dcomp.visual_hwnd
            assert new_hwnd != old_hwnd
            # The old visual HWND must never be moved/resized while holding its old swapchain.
            assert all(called_hwnd != old_hwnd for called_hwnd, _ in swp_calls)
            assert window.global_anchor() == anchor_before
            pet_rect = wintypes.RECT()
            vis_rect = wintypes.RECT()
            assert api.user32.GetWindowRect(int(window.winId()), ctypes.byref(pet_rect))
            assert api.user32.GetWindowRect(new_hwnd, ctypes.byref(vis_rect))
            assert (pet_rect.left, pet_rect.top, pet_rect.right, pet_rect.bottom) == (
                vis_rect.left, vis_rect.top, vis_rect.right, vis_rect.bottom
            )
            assert int(api.user32.GetWindow(int(window.winId()), mod._GW_HWNDNEXT)) == new_hwnd
            hwnds.append(new_hwnd)

        # Retired visuals drain automatically via the coarse timer without leaking HWNDs.
        qtbot.waitUntil(lambda: all(not api.user32.IsWindow(h) for h in hwnds[:-1]), timeout=1000)
        assert api.user32.IsWindow(hwnds[-1])
    finally:
        api.user32.SetWindowPos = orig_swp
        window.close()
        QApplication.processEvents()
    assert all(not api.user32.IsWindow(h) for h in hwnds)


def test_dcomp_ensure_hit_window_reconfigures_when_lwa_or_transparent_reset():
    from shiyi_desktop_pet import _dcomp_presenter as mod

    state = {"ex": mod._WS_EX_LAYERED, "lwa_ok": False, "alpha": 0, "flags": 0, "rgns": [], "set_lwa": 0}

    def get_long(hwnd, idx):
        return state["ex"]

    def set_long(hwnd, idx, val):
        prev = state["ex"]
        state["ex"] = val
        if not (val & mod._WS_EX_LAYERED):
            state["lwa_ok"], state["alpha"], state["flags"] = False, 0, 0
        return prev

    def set_lwa(hwnd, key, alpha, flags):
        state["lwa_ok"], state["alpha"], state["flags"] = True, alpha, flags
        state["set_lwa"] += 1
        return True

    def get_lwa(hwnd, key_ptr, alpha_ptr, flags_ptr):
        if not state["lwa_ok"]:
            return False
        ctypes.cast(alpha_ptr, ctypes.POINTER(ctypes.c_ubyte)).contents.value = state["alpha"]
        ctypes.cast(flags_ptr, ctypes.POINTER(wintypes.DWORD)).contents.value = state["flags"]
        return True

    def set_rgn(hwnd, rgn, redraw):
        state["rgns"].append(rgn)
        return 1

    presenter = object.__new__(DCompPresenter)
    presenter._closed = False
    presenter._pet_hwnd = 42
    presenter._pet_layered_configured = True
    presenter._click_through = False
    presenter._api = SimpleNamespace(
        get_window_long=get_long,
        set_window_long=set_long,
        user32=SimpleNamespace(
            SetLayeredWindowAttributes=set_lwa,
            GetLayeredWindowAttributes=get_lwa,
            SetWindowRgn=set_rgn,
        ),
        gdi32=SimpleNamespace(CreateRectRgn=lambda *a: 777, DeleteObject=lambda h: True),
    )

    # Simulated Qt setWindowFlag wiping LWA_ALPHA while keeping WS_EX_LAYERED.
    assert presenter.ensure_hit_window() is True
    assert state["set_lwa"] == 1
    assert state["lwa_ok"] and state["alpha"] == 1 and state["flags"] == mod._LWA_ALPHA
    assert state["ex"] & mod._WS_EX_TRANSPARENT
    assert presenter._click_through is True

    # Steady state is a no-op.
    assert presenter.ensure_hit_window() is False
    assert state["set_lwa"] == 1

    # Desynced WS_EX_TRANSPARENT bit is also resynced without touching LWA_ALPHA.
    state["ex"] &= ~mod._WS_EX_TRANSPARENT
    assert presenter.ensure_hit_window() is True
    assert state["ex"] & mod._WS_EX_TRANSPARENT
    assert state["set_lwa"] == 1


def test_dcomp_pin_toggle_preserves_lwa_hit_testing(qtbot):
    """Toggling WindowStaysOnTopHint (pin button) must not leave pet_hwnd permanently click-through."""
    if not _is_windows_gui():
        pytest.skip("Windows GUI DirectComposition test")
    from shiyi_desktop_pet import _dcomp_presenter as mod

    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog, use_window_mask=False, enable_dcomp=True)
    qtbot.addWidget(window)
    window.move(220, 220)
    window.set_frame(_asymmetric_frame(200, 200), 100, preserve_anchor=False)
    window.show()
    QApplication.processEvents()

    api = mod._Win32Api.get()
    user32 = api.user32
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND

    try:
        assert window.hardware_accelerated and window._dcomp is not None
        for topmost in (False, True, False, True):
            window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            window.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, topmost)
            window.show()
            QApplication.processEvents()

            hwnd = int(window.winId())
            assert window.hardware_accelerated and window._dcomp is not None
            window._dcomp.set_click_through(False)

            alpha = ctypes.c_ubyte(0)
            flags = wintypes.DWORD(0)
            assert user32.GetLayeredWindowAttributes(hwnd, None, ctypes.byref(alpha), ctypes.byref(flags))
            assert (flags.value & mod._LWA_ALPHA) and alpha.value == 1

            pet_ex = api.get_window_long(hwnd, mod._GWL_EXSTYLE)
            vis_ex = api.get_window_long(window._dcomp.visual_hwnd, mod._GWL_EXSTYLE)
            assert bool(pet_ex & mod._WS_EX_TOPMOST) is topmost
            assert bool(vis_ex & mod._WS_EX_TOPMOST) is topmost
            assert int(user32.GetWindow(hwnd, mod._GW_HWNDNEXT)) == window._dcomp.visual_hwnd

            rect = wintypes.RECT()
            assert user32.GetWindowRect(hwnd, ctypes.byref(rect))
            center = wintypes.POINT((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
            assert int(user32.WindowFromPoint(center)) == hwnd
    finally:
        window.close()
        QApplication.processEvents()
