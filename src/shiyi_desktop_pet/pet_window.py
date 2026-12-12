"""Transparent, alpha-shaped widget used to render and interact with the pet."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import replace
import logging
import math
import sys

from PySide6.QtCore import (
    QByteArray, QEvent, QPoint, QPointF, QRect, QRectF, QSizeF, QThreadPool, QTimer, Qt, Signal,
)
from PySide6.QtGui import (
    QBitmap,
    QCursor,
    QGuiApplication,
    QImage,
    QMouseEvent,
    QPaintEvent,
    QPainter,
)
from PySide6.QtWidgets import QWidget

from ._animation_atlas import AtlasFrameError
from ._dcomp_presenter import DCompPresenter
from .animation_catalog import AnimationCatalog
from .async_preloader import SurfaceCache, scale_surface, surface_sizes, window_mask_image
from .hit_zones import BodyHit
from .render_resources import DecodeSession, ScopedSurfaceCache
from .models import ActionId, RenderedFrame

_LOGGER = logging.getLogger(__name__)
_WM_CANCELMODE = 0x001F
_WM_NCHITTEST = 0x0084
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_LBUTTONDBLCLK = 0x0203
_WM_CAPTURECHANGED = 0x0215
_HTTRANSPARENT = -1
_WS_EX_LAYERED = 0x00080000
_ULW_ALPHA = 0x00000002
_AC_SRC_OVER = 0
_AC_SRC_ALPHA = 1
_DIB_RGB_COLORS = 0
_BI_RGB = 0

if sys.platform == "win32":
    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", _BITMAPINFOHEADER),
            ("bmiColors", wintypes.DWORD * 3),
        ]

    class _BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", ctypes.c_ubyte),
            ("BlendFlags", ctypes.c_ubyte),
            ("SourceConstantAlpha", ctypes.c_ubyte),
            ("AlphaFormat", ctypes.c_ubyte),
        ]

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _screen_to_client = _user32.ScreenToClient
    _screen_to_client.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.POINT))
    _screen_to_client.restype = wintypes.BOOL
    _get_exstyle = _user32.GetWindowLongW
    _get_exstyle.argtypes = (wintypes.HWND, ctypes.c_int)
    _get_exstyle.restype = wintypes.LONG
    _set_exstyle = _user32.SetWindowLongW
    _set_exstyle.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.LONG)
    _set_exstyle.restype = wintypes.LONG
    _get_window_rect = _user32.GetWindowRect
    _get_window_rect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    _get_window_rect.restype = wintypes.BOOL
    _get_dc = _user32.GetDC
    _get_dc.argtypes = (wintypes.HWND,)
    _get_dc.restype = wintypes.HDC
    _release_dc = _user32.ReleaseDC
    _release_dc.argtypes = (wintypes.HWND, wintypes.HDC)
    _release_dc.restype = ctypes.c_int
    _update_layered_window = _user32.UpdateLayeredWindow
    _update_layered_window.argtypes = (
        wintypes.HWND,
        wintypes.HDC,
        ctypes.POINTER(wintypes.POINT),
        ctypes.POINTER(wintypes.SIZE),
        wintypes.HDC,
        ctypes.POINTER(wintypes.POINT),
        wintypes.COLORREF,
        ctypes.POINTER(_BLENDFUNCTION),
        wintypes.DWORD,
    )
    _update_layered_window.restype = wintypes.BOOL
    _create_compatible_dc = _gdi32.CreateCompatibleDC
    _create_compatible_dc.argtypes = (wintypes.HDC,)
    _create_compatible_dc.restype = wintypes.HDC
    _delete_dc = _gdi32.DeleteDC
    _delete_dc.argtypes = (wintypes.HDC,)
    _delete_dc.restype = wintypes.BOOL
    _create_dib_section = _gdi32.CreateDIBSection
    _create_dib_section.argtypes = (
        wintypes.HDC,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    )
    _create_dib_section.restype = wintypes.HBITMAP
    _select_object = _gdi32.SelectObject
    _select_object.argtypes = (wintypes.HDC, wintypes.HGDIOBJ)
    _select_object.restype = wintypes.HGDIOBJ
    _delete_object = _gdi32.DeleteObject
    _delete_object.argtypes = (wintypes.HGDIOBJ,)
    _delete_object.restype = wintypes.BOOL


def _present_win32_layered_atomic(
    hwnd: int,
    phys_x: int,
    phys_y: int,
    phys_w: int,
    phys_h: int,
    image: QImage,
    *,
    mirrored: bool,
    dib_w: int | None = None,
) -> bool:
    """Atomically move, resize, and update a Win32 WS_EX_LAYERED window in one DWM transaction.

    When *dib_w* differs from *phys_w* by 1 px, the image is still drawn at exact
    ``(0, 0, phys_w, phys_h)`` alignment so a subsequent ``setGeometry`` always
    triggers ``WM_WINDOWPOSCHANGED`` inside Qt without flashing the previous bitmap.
    """
    surface_w = phys_w if dib_w is None else dib_w
    if (
        sys.platform != "win32"
        or not hwnd
        or phys_w <= 0
        or phys_h <= 0
        or surface_w <= 0
        or image.isNull()
    ):
        return False
    if not (_get_exstyle(hwnd, -20) & _WS_EX_LAYERED):
        return False
    screen_dc = _get_dc(None)
    if not screen_dc:
        return False
    mem_dc = None
    hbmp = None
    old_obj = None
    try:
        mem_dc = _create_compatible_dc(screen_dc)
        if not mem_dc:
            return False
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = surface_w
        bmi.bmiHeader.biHeight = -phys_h  # top-down DIB matching QImage scanline order
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = _BI_RGB
        bits_ptr = ctypes.c_void_p()
        hbmp = _create_dib_section(
            mem_dc, ctypes.byref(bmi), _DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0
        )
        if not hbmp or not bits_ptr.value:
            return False
        old_obj = _select_object(mem_dc, hbmp)
        src = image
        if src.format() != QImage.Format.Format_ARGB32_Premultiplied:
            src = src.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        src_1x = QImage(src)
        if src_1x.devicePixelRatio() != 1.0:
            src_1x.setDevicePixelRatio(1.0)
        buf = (ctypes.c_ubyte * (surface_w * phys_h * 4)).from_address(int(bits_ptr.value))
        dib_image = QImage(
            buf, surface_w, phys_h, surface_w * 4, QImage.Format.Format_ARGB32_Premultiplied
        )
        dib_image.setDevicePixelRatio(1.0)
        if surface_w > phys_w:
            dib_image.fill(0)
        painter = QPainter(dib_image)
        try:
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            if mirrored:
                painter.translate(float(phys_w), 0.0)
                painter.scale(-1.0, 1.0)
            if (src_1x.width(), src_1x.height()) == (phys_w, phys_h):
                painter.drawImage(QPoint(0, 0), src_1x)
            else:
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                painter.drawImage(QRectF(0.0, 0.0, float(phys_w), float(phys_h)), src_1x)
        finally:
            painter.end()
        del painter, dib_image, buf
        pt_dst = wintypes.POINT(phys_x, phys_y)
        sz_dst = wintypes.SIZE(surface_w, phys_h)
        pt_src = wintypes.POINT(0, 0)
        blend = _BLENDFUNCTION(_AC_SRC_OVER, 0, 255, _AC_SRC_ALPHA)
        return bool(
            _update_layered_window(
                hwnd,
                screen_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(sz_dst),
                mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                _ULW_ALPHA,
            )
        )
    finally:
        if mem_dc and old_obj:
            _select_object(mem_dc, old_obj)
        if hbmp:
            _delete_object(hbmp)
        if mem_dc:
            _delete_dc(mem_dc)
        _release_dc(None, screen_dc)


def _set_raster_click_through(hwnd: int, enabled: bool) -> bool:
    # Only toggle WS_EX_TRANSPARENT on Qt's layered HWND. A window region would clip the VFX.
    style = _get_exstyle(hwnd, -20)
    requested = style | 0x20 if enabled else style & ~0x20
    if style != requested:
        _set_exstyle(hwnd, -20, requested)
    return bool(_get_exstyle(hwnd, -20) & 0x20) == enabled


class PetWindow(QWidget):
    """Render frames and publish user intent without making behavior decisions."""

    action_requested = Signal(object)
    body_pressed = Signal()
    body_released = Signal()
    body_clicked = Signal(object)
    menu_requested = Signal(QPoint)
    drag_started = Signal()
    drag_moved = Signal(QPoint)
    drag_finished = Signal(QPoint)
    drag_cancelled = Signal()
    input_geometry_changed = Signal(str)
    stacking_changed = Signal(str)
    close_requested = Signal(str)
    device_pixel_ratio_changed = Signal()
    visual_visibility_changed = Signal(bool)
    _standalone_surface_ready = Signal(int, object, object)

    def __init__(
        self,
        catalog: AnimationCatalog,
        parent: QWidget | None = None,
        *,
        instance_id: str = "main",
        use_window_mask: bool = True,
        enable_dcomp: bool = False,
        decode_session: DecodeSession | None = None,
    ) -> None:
        super().__init__(parent)
        self.instance_id = instance_id
        self._closing = False
        self._catalog = catalog
        self._use_window_mask = bool(use_window_mask)
        self._enable_dcomp = bool(enable_dcomp)
        self._dcomp: DCompPresenter | None = None
        self._dcomp_hwnd: int = 0
        self._dcomp_failed = False
        self._last_dcomp_hresult: int | None = None
        self._raster_transparent_hwnd = 0
        self._dcomp_presented_key: tuple[object, ...] | None = None
        self._current_frame: RenderedFrame | None = None
        self._tick_geometry: QRect | None = None
        self._tick_needs_present = False
        self._frame_presented = False
        self._after_frame: Callable[[], None] | None = None
        self._suppress_resize_present = False
        self._force_next_repaint = False
        self._scaled_image = QImage()
        self._scaled_mask: QImage | None = None
        self._preview_base_image: QImage | None = None
        self._scaled_body_rect = QRectF()
        self._image_body_rect = QRectF()
        self._actor_footprint = False
        self._geometry_form: str | None = None
        self._form_head_ratios: dict[tuple[str, object], tuple[float, float]] = {}
        self._last_form_key: str | None = None
        self._scale_percent = 100
        self._scale_preview = False
        self._surface_serial = 0
        self._standalone_surface_ready.connect(self._accept_standalone_surface, Qt.ConnectionType.QueuedConnection)
        self._surface_cache = decode_session.surface_cache if decode_session is not None else SurfaceCache()
        self._render_session = decode_session
        if decode_session is not None:
            decode_session.set_visible(self.isVisible())
        self._pending_press_offset: QPointF | None = None
        self._pending_press_position: QPointF | None = None
        self._native_left_up_pending = False
        self._queued_native_presses: deque[tuple[int, bool]] = deque()
        self._pressed_body_hit: BodyHit | None = None
        self._pending_body_hit: BodyHit | None = None
        self._drag_active = False
        self._dispatching_single_click = False
        self._dispatching_body_click = False
        self.body_hit_context: Callable[[], tuple[int, str]] | None = None
        self.media_blocked_supplier: Callable[[], bool] | None = None
        self.atlas_error_handler: Callable[[AtlasFrameError], None] | None = None

        self._single_click_timer = QTimer(self)
        self._single_click_timer.setSingleShot(True)
        self._single_click_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._single_click_timer.timeout.connect(self._confirm_single_click)

        self._dcomp_hit_timer = QTimer(self)
        self._dcomp_hit_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._dcomp_hit_timer.setInterval(30)
        self._dcomp_hit_timer.timeout.connect(self._poll_dcomp_state)

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMouseTracking(True)

    @property
    def current_frame(self) -> RenderedFrame | None:
        return self._current_frame

    @property
    def displayed_surface(self) -> tuple[QImage, QImage | None]:
        """Retain the pixels and mask independently of the surface cache."""
        return self._scaled_image, self._scaled_mask

    def displayed_image_bytes(self) -> int:
        return self._scaled_image.sizeInBytes()

    @property
    def scale_percent(self) -> int:
        return self._scale_percent

    @property
    def uses_window_mask(self) -> bool:
        return self._use_window_mask

    @property
    def hardware_accelerated(self) -> bool:
        return self._dcomp is not None and self._dcomp.active

    @property
    def presentation_backend(self) -> str:
        return "dcomp" if self.hardware_accelerated else "raster"

    @property
    def dcomp_creation_hresult(self) -> int | None:
        return getattr(self._dcomp, "creation_hresult", self._last_dcomp_hresult)

    @property
    def dispatching_single_click(self) -> bool:
        """True while delivering the confirmed left click's random action."""
        return self._dispatching_single_click

    @property
    def body_press_active(self) -> bool:
        return self._pressed_body_hit is not None and not self._drag_active

    @property
    def body_click_pending(self) -> bool:
        """A real body press or a released click still waiting for a possible double click."""
        return (
            self.body_press_active
            or (self._pending_body_hit is not None and self._single_click_timer.isActive())
        )

    @property
    def click_retry_delay_ms(self) -> int:
        if self.body_press_active:
            return 80
        if self.body_click_pending:
            return max(25, self._single_click_timer.remainingTime() + 1)
        return 0

    @property
    def active_drag_press(self) -> QPointF | None:
        return self._pending_press_position if self._drag_active else None

    @property
    def dispatching_body_click(self) -> bool:
        """True during the legacy action signal for an already dispatched body click."""
        return self._dispatching_body_click

    def _dcomp_eligible(self) -> bool:
        return (
            self._enable_dcomp
            and not self._dcomp_failed
            and sys.platform == "win32"
            and not self._use_window_mask
            and QGuiApplication.platformName() == "windows"
            and not self.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        )

    def _ensure_dcomp(self) -> bool:
        if not self._dcomp_eligible() or not self.isVisible():
            return False
        hwnd = int(self.winId())
        if not hwnd:
            return False
        if self._dcomp is not None and self._dcomp.active and self._dcomp_hwnd == hwnd:
            if not self._dcomp_hit_timer.isActive():
                self._dcomp_hit_timer.start()
            return True
        if self._dcomp is not None:
            self._teardown_dcomp(permanent=False)
        try:
            self._restore_raster_input()
            presenter = DCompPresenter(hwnd)
        except Exception as error:
            self._last_dcomp_hresult = getattr(error, "hresult", None)
            _LOGGER.warning("DirectComposition init failed, using CPU QPainter: %s", error)
            self._dcomp_failed = True
            return False
        self._dcomp = presenter
        self._dcomp_hwnd = hwnd
        self.setAttribute(Qt.WidgetAttribute.WA_PaintOnScreen, True)
        self._dcomp.sync_geometry(visible=True, force_zorder=True)
        self._sync_dcomp_click_through()
        self._dcomp_hit_timer.start()
        return True

    def _teardown_dcomp(self, *, permanent: bool = False) -> None:
        self._dcomp_hit_timer.stop()
        presenter, self._dcomp = self._dcomp, None
        self._dcomp_hwnd = 0
        self._dcomp_presented_key = None
        if permanent:
            self._dcomp_failed = True
        if presenter is not None:
            self._last_dcomp_hresult = getattr(presenter, "creation_hresult", None)
            presenter.close()
        if self.testAttribute(Qt.WidgetAttribute.WA_PaintOnScreen):
            self.setAttribute(Qt.WidgetAttribute.WA_PaintOnScreen, False)

    def _sync_dcomp_click_through(self) -> None:
        presenter = self._dcomp
        if presenter is None or not presenter.active or not self.isVisible():
            return
        if self._drag_active or self._pending_press_offset is not None:
            presenter.set_click_through(False)
            return
        local_pos = QPointF(self.mapFromGlobal(QCursor.pos()))
        presenter.set_click_through(not self.body_hit_test(local_pos))

    def _poll_dcomp_state(self) -> None:
        if self._dcomp is not None and self._dcomp.active and self.isVisible():
            self._dcomp.repair_zorder()
            self._sync_dcomp_click_through()
        else:
            self._sync_raster_input()

    def _restore_raster_input(self) -> None:
        if self._raster_transparent_hwnd:
            if int(self.effectiveWinId() or 0) == self._raster_transparent_hwnd:
                _set_raster_click_through(self._raster_transparent_hwnd, False)
            self._raster_transparent_hwnd = 0

    def _sync_raster_input(self) -> None:
        if not (self._actor_footprint and self.isVisible() and not self.isMinimized()
                and sys.platform == "win32" and QGuiApplication.platformName() == "windows"):
            self._restore_raster_input()
            if not self.hardware_accelerated:
                self._dcomp_hit_timer.stop()
            return
        hwnd = int(self.winId())
        captured = self._pending_press_offset is not None or self._drag_active
        outside = not captured and not self.body_hit_test(QPointF(self.mapFromGlobal(QCursor.pos())))
        if outside and self._raster_transparent_hwnd != hwnd:
            if _set_raster_click_through(hwnd, True):
                self._raster_transparent_hwnd = hwnd
        elif not outside:
            self._restore_raster_input()
        if not self._dcomp_hit_timer.isActive():
            self._dcomp_hit_timer.start()

    def _dcomp_frame_key(self) -> tuple[object, ...] | None:
        frame = self._current_frame
        if frame is None or self._scaled_image.isNull():
            return None
        return (
            frame.identity,
            self._scale_percent,
            round(max(1.0, float(self.devicePixelRatioF())) * 1000),
            frame.mirrored,
            self.width(),
            self.height(),
        )

    def _present_current_frame(self) -> None:
        force_repaint = self._force_next_repaint
        self._force_next_repaint = False
        if self.isVisible() and self._dcomp_eligible():
            self._ensure_dcomp()
        presenter = self._dcomp
        if (
            presenter is not None
            and presenter.active
            and self.isVisible()
            and self._current_frame is not None
            and not self._scaled_image.isNull()
        ):
            if presenter.present(self._scaled_image, mirrored=self._current_frame.mirrored):
                self._dcomp_presented_key = self._dcomp_frame_key()
                self._finish_frame_presentation()
                return
            self._teardown_dcomp(permanent=True)
        if self._actor_footprint or self._raster_transparent_hwnd or self._dcomp_hit_timer.isActive():
            self._sync_raster_input()
        if (self._actor_footprint or force_repaint) and self.isVisible():
            # The presentation clock already chose this pose. Deferring it to a
            # second Qt update deadline can consume another display interval.
            self.repaint()
        else:
            self.update()

    def _present_layered_geometry_atomic(self, rect: QRect) -> bool:
        """Update position, size, and layered pixels atomically before setGeometry on Windows.

        Prevents Win32 SetWindowPos from flashing the previous bitmap (e.g. a 384x496 idle pet)
        at the new wide-canvas top-left (448 px left) before Qt's repaint updates the layered DIB.
        """
        if (
            sys.platform != "win32"
            or QGuiApplication.platformName() != "windows"
            or self.hardware_accelerated
            or not self.isVisible()
            or self._current_frame is None
            or self._scaled_image.isNull()
        ):
            return False
        hwnd = int(self.effectiveWinId() or 0)
        if not hwnd:
            return False
        win_rect = wintypes.RECT()
        if not _get_window_rect(hwnd, ctypes.byref(win_rect)):
            return False
        old_rect = self.geometry()
        dpr = max(1.0, float(self.devicePixelRatioF()))
        old_phys_w = max(1, int(win_rect.right - win_rect.left))
        phys_x = int(win_rect.left) + math.floor(rect.x() * dpr + 0.5) - math.floor(old_rect.x() * dpr + 0.5)
        phys_y = int(win_rect.top) + math.floor(rect.y() * dpr + 0.5) - math.floor(old_rect.y() * dpr + 0.5)
        phys_w = max(1, math.floor(rect.width() * dpr + 0.5))
        phys_h = max(1, math.floor(rect.height() * dpr + 0.5))
        # Keep the pre-painted layered surface 1 physical pixel narrower (or wider)
        # than phys_w so Qt's subsequent SetWindowPos still fires WM_WINDOWPOSCHANGED
        # and resizes QWindowsBackingStore cleanly, with zero old-bitmap flash.
        pre_w = phys_w - 1 if (phys_w > 1 and phys_w - 1 != old_phys_w) else phys_w + 1
        mirrored = bool(getattr(self._current_frame, "mirrored", False))
        return _present_win32_layered_atomic(
            hwnd, phys_x, phys_y, phys_w, phys_h, self._scaled_image, mirrored=mirrored, dib_w=pre_w
        )

    def _confirm_single_click(self) -> None:
        if self._closing:
            return
        hit = self._pending_body_hit
        self._pending_body_hit = None
        self._dispatching_single_click = True
        try:
            if hit is not None:
                self.body_clicked.emit(hit)
            self._dispatching_body_click = hit is not None
            self.action_requested.emit(ActionId.RANDOM)
        finally:
            self._dispatching_body_click = False
            self._dispatching_single_click = False

    def cancel_pending_click(self) -> None:
        """Discard the delayed single-click action when another intent takes over."""
        self._single_click_timer.stop()
        self._pending_body_hit = None
        self._pressed_body_hit = None

    def begin_close(self) -> None:
        """Retire pointer interactions and release any live scale preview."""
        self._closing = True
        self._discard_frame_presentation()
        self.cancel_pending_click()
        self._clear_drag_state()
        self._scale_preview = False
        self._preview_base_image = None

    def release_render_buffers(self) -> None:
        """Release the hidden window's composited pixels without scheduling a paint."""
        self._discard_frame_presentation()
        self.cancel_pending_click()
        self._teardown_dcomp(permanent=False)
        self._scaled_image = QImage()
        self._scaled_mask = None
        self._preview_base_image = None
        self._clear_surface_cache()
        if self._current_frame is not None:
            self._current_frame = self._current_frame.body_only()

    def _clear_surface_cache(self) -> None:
        self._surface_cache.clear()

    def set_render_session(self, session: DecodeSession) -> None:
        previous = self._render_session
        if previous is not None and previous is not session:
            previous.set_visible(False)
        if previous is None or self._surface_cache is not previous.surface_cache:
            self._surface_cache.clear()
        self._render_session = session
        self._surface_cache = session.surface_cache
        session.set_visible(self.isVisible())
        self._dcomp_presented_key = None

    def _is_media_blocked(self) -> bool:
        supplier = self.media_blocked_supplier
        return bool(supplier()) if supplier is not None else False

    def _scale_preview_surface(
        self, frame: RenderedFrame, scale_percent: int, screen_dpr: float
    ) -> QImage:
        """Scale directly from the currently displayed surface during live slider drag (zero disk I/O)."""
        base = self._preview_base_image
        if base is None or base.isNull():
            base = self._scaled_image if not self._scaled_image.isNull() else frame.image
            self._preview_base_image = base
        if base.isNull():
            return base
        if base.format() != QImage.Format.Format_ARGB32_Premultiplied:
            base = base.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        if self.hardware_accelerated:
            # DirectComposition scales the existing texture on GPU with zero CPU resampling.
            return base
        _, _, width, height = surface_sizes(frame, scale_percent, screen_dpr)
        if (base.width(), base.height()) != (width, height):
            scaled = base.scaled(
                width,
                height,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            if not scaled.isNull():
                base = scaled
        elif base.devicePixelRatio() != screen_dpr:
            base = QImage(base)
        if base.devicePixelRatio() != screen_dpr:
            base.setDevicePixelRatio(screen_dpr)
        return base

    def _scaled_surface(
        self,
        frame: RenderedFrame,
        scale_percent: int,
        screen_dpr: float,
        *,
        preview: bool = False,
    ) -> tuple[RenderedFrame, QImage]:
        if preview:
            return frame, self._scale_preview_surface(frame, scale_percent, screen_dpr)
        self._preview_base_image = None
        cap_to_native = self.hardware_accelerated
        identity = frame.identity
        catalog = self._catalog
        action = identity[1] if len(identity) > 1 else None
        canonical = self._canonical_surface_key(frame)
        cached = self._surface_cache.get(
            canonical or identity, scale_percent, screen_dpr, cap_to_native=cap_to_native
        )
        if cached is not None:
            if canonical is not None:
                frame = replace(frame, image=cached, body_image=cached)
            return frame, cached
        source = frame
        degraded = False
        if (
            frame.native_size is not None
            and (frame.image.width(), frame.image.height()) != frame.native_size
        ):
            if self._is_media_blocked():
                degraded = True
            else:
                try:
                    strip_source = catalog.rehydrate_strip_frame(frame) if canonical is not None else None
                    if strip_source is None:
                        canonical = None
                        source = catalog.rehydrate_frame(frame)
                    else:
                        source = strip_source
                except AtlasFrameError as error:
                    if self.atlas_error_handler is None:
                        raise
                    self.atlas_error_handler(error)
                    degraded = True
        scaled = scale_surface(
            source,
            scale_percent,
            screen_dpr,
            cap_to_native=cap_to_native,
        )
        if (
            source.mirrored != frame.mirrored
            or source.canonical_x_flipped != frame.canonical_x_flipped
        ):
            # Composed fallback may already have mirrored the pixels on the CPU.
            canonical = None
            frame = replace(
                frame, image=scaled, body_image=source.body_image, body_rect=source.body_rect,
                anchor=source.anchor, mirrored=source.mirrored,
                canonical_x_flipped=source.canonical_x_flipped,
            )
        elif canonical is not None and not degraded:
            frame = replace(
                frame, image=scaled, body_image=scaled, body_rect=source.body_rect,
                anchor=source.anchor,
            )
        if not degraded:
            resident = (
                action in catalog.action_ids
                and catalog.prefers_resident_surfaces(
                    action, scale_percent, screen_dpr,
                    budget_bytes=self._surface_cache.resident_budget_bytes,
                    cap_to_native=cap_to_native,
                )
            )
            unmirrored = (
                replace(frame, mirrored=False, canonical_x_flipped=False)
                if canonical is not None else None
            )
            mask = (
                window_mask_image(unmirrored, scaled, scale_percent, screen_dpr)
                if unmirrored is not None and self._use_window_mask else None
            )
            self._surface_cache.put(
                canonical or identity, scale_percent, screen_dpr, scaled,
                frame=unmirrored, mask=mask, resident=resident,
                priority=catalog.resident_priority(action) if resident else 0,
                cap_to_native=cap_to_native,
            )
        return frame, scaled

    def _canonical_surface_key(self, frame: RenderedFrame):
        identity = frame.identity
        catalog = self._catalog
        if (frame.native_size is not None and len(identity) == 5 and identity[0] == catalog.pet_id
                and identity[1] in catalog.action_ids and isinstance(identity[2], str)
                and isinstance(identity[3], int)
                and frame.mirrored == (catalog.definition(identity[1]).mirror_of is not None)):
            return catalog.strip_surface_key(identity[1], identity[3], identity[2])
        return None

    def _standalone_dpr_change(self, frame: RenderedFrame) -> None:
        """Standalone preview windows have no PetInstance to request their new surface."""
        self._surface_serial += 1
        serial = self._surface_serial
        scale, dpr, cap = self._scale_percent, self.devicePixelRatioF(), self.hardware_accelerated
        canonical = self._canonical_surface_key(frame)
        cached = self._surface_cache.get(canonical or frame.identity, scale, dpr, cap_to_native=cap)
        if cached is not None:
            if canonical is not None:
                frame = replace(frame, image=cached, body_image=cached)
            self.set_frame(frame, scale, prescaled=cached)
            return
        if self._is_media_blocked() or self._closing or not self.isVisible():
            return
        catalog = self._catalog
        signal = self._standalone_surface_ready
        mask_needed = self.uses_window_mask

        def render() -> None:
            result = error = None
            try:
                source = catalog.rehydrate_strip_frame(frame) if canonical is not None else None
                key = canonical if source is not None else frame.identity
                if source is None:
                    source = catalog.rehydrate_frame(frame)
                surface = scale_surface(source, scale, dpr, cap_to_native=cap)
                display = replace(source, image=surface, body_image=surface) if key == canonical else source
                mask = window_mask_image(display, surface, scale, dpr) if mask_needed else None
                result = key, display, surface, mask, scale, dpr, cap
            except Exception as exc:
                error = exc
            try:
                signal.emit(serial, result, error)
            except RuntimeError:
                pass  # The standalone widget was destroyed during the read.

        QThreadPool.globalInstance().start(render)

    def _accept_standalone_surface(self, serial: int, result, error) -> None:
        if serial != self._surface_serial or self._closing or not self.isVisible():
            return
        if error is not None:
            if isinstance(error, AtlasFrameError) and self.atlas_error_handler is not None:
                self.atlas_error_handler(error)
            else:
                _LOGGER.warning("Could not resize preview surface: %s", error)
            return
        key, frame, surface, mask, scale, dpr, cap = result
        if dpr == self.devicePixelRatioF() and cap == self.hardware_accelerated:
            self._surface_cache.put(key, scale, dpr, surface, cap_to_native=cap)
            self.set_frame(frame, scale, prescaled=surface, prescaled_mask=mask)

    def set_frame(
        self,
        frame: RenderedFrame,
        scale_percent: int,
        *,
        preserve_anchor: bool = True,
        preview: bool = False,
        prescaled: QImage | None = None,
        prescaled_mask: QImage | None = None,
    ) -> None:
        """Display *frame* while keeping its public anchor stationary."""
        if scale_percent <= 0:
            raise ValueError("scale_percent must be positive")

        self._discard_frame_presentation()
        self._surface_serial += 1
        previous = self._current_frame
        form_key = self.body_hit_context()[1] if self.body_hit_context is not None else self._last_form_key
        if (self._actor_footprint and self._tick_geometry is not None and prescaled is not None
                and previous is not None and frame.native_size is not None and not preview and not self._scale_preview
                and self._scale_percent == scale_percent and self._geometry_form == form_key
                and previous.identity[:3] == frame.identity[:3] and previous.native_size == frame.native_size
                and previous.body_rect == frame.body_rect and previous.anchor == frame.anchor
                and previous.canonical_x_flipped == frame.canonical_x_flipped and previous.pixel_ratio == frame.pixel_ratio):
            self._current_frame = frame
            self._scaled_image = prescaled
            self._tick_needs_present = True
            return
        anchor_global = self.global_anchor() if preserve_anchor else None

        self._scale_percent = scale_percent
        self._scale_preview = preview
        screen_dpr = max(1.0, float(self.devicePixelRatioF()))
        if prescaled is not None:
            if not preview:
                self._preview_base_image = None
            self._scaled_image = prescaled
        else:
            frame, self._scaled_image = self._scaled_surface(
                frame, scale_percent, screen_dpr, preview=preview
            )
        self._current_frame = frame
        source_dpr = max(1.0, float(frame.pixel_ratio))
        logical_scale = (scale_percent / 100.0) / source_dpr
        width, height, _, _ = surface_sizes(frame, scale_percent, screen_dpr)
        self._image_body_rect = QRectF(
            frame.body_rect.x() * logical_scale,
            frame.body_rect.y() * logical_scale,
            frame.body_rect.width() * logical_scale,
            frame.body_rect.height() * logical_scale,
        )
        self._geometry_form = form_key
        actor_rect = self._catalog.actor_rect(frame, form_key) if hasattr(self._catalog, "actor_rect") else None
        self._actor_footprint = actor_rect is not None
        if actor_rect is not None:
            factor = scale_percent / 100.0
            self._scaled_body_rect = QRectF(actor_rect.topLeft() * factor, actor_rect.size() * factor)
        else:
            self._scaled_body_rect = self._image_body_rect

        self._scaled_mask = None
        if self._use_window_mask and actor_rect is None:
            if prescaled_mask is not None:
                mask = prescaled_mask
            else:
                mask_frame = (
                    frame
                    if frame.native_size is None or frame.image is self._scaled_image
                    else replace(frame, image=self._scaled_image)
                )
                mask = window_mask_image(
                    mask_frame, self._scaled_image, scale_percent, screen_dpr
                )
            self._scaled_mask = mask
            self.setMask(QBitmap.fromImage(mask))
        elif not self.mask().isEmpty():
            self.clearMask()

        origin = (
            anchor_global - self._scaled_anchor()
            if anchor_global is not None
            else self._frame_geometry().topLeft()
        )
        if self._tick_geometry is not None:
            self._apply_geometry(QRect(origin.x(), origin.y(), width, height))
            self._tick_needs_present = True
        else:
            self._commit_presentation(QRect(origin.x(), origin.y(), width, height), True)

    def _frame_geometry(self) -> QRect:
        return self.geometry() if self._tick_geometry is None else self._tick_geometry

    def global_anchor(self) -> QPoint | None:
        if self._current_frame is None:
            return None
        return self._frame_geometry().topLeft() + self._scaled_anchor()

    def move_anchor(self, anchor: QPoint) -> None:
        rect = QRect(self._frame_geometry())
        rect.moveTopLeft(anchor - self._scaled_anchor())
        self._apply_geometry(rect)

    def _apply_geometry(self, rect: QRect) -> None:
        if self._tick_geometry is not None:
            self._tick_geometry = rect
        elif self.geometry() != rect:
            self.setGeometry(rect)

    @contextmanager
    def presentation_tick(self):
        if self._tick_geometry is not None:
            yield
            return
        self._tick_geometry = self.geometry()
        self._tick_needs_present = False
        try:
            yield
        finally:
            rect, self._tick_geometry = self._tick_geometry, None
            needs_present, self._tick_needs_present = self._tick_needs_present, False
            self._commit_presentation(rect, needs_present)

    @property
    def presentation_active(self) -> bool:
        return self._tick_geometry is not None

    @property
    def frame_pending(self) -> bool:
        return self._tick_needs_present

    @property
    def frame_presented(self) -> bool:
        return self._frame_presented

    def after_frame_presented(self, callback: Callable[[], None]) -> None:
        """Run once after the current surface is drawn, unless it is discarded first."""
        self._after_frame = callback

    def _discard_frame_presentation(self) -> None:
        self._frame_presented = False
        self._after_frame = None

    def _finish_frame_presentation(self) -> None:
        if self._closing or not self.isVisible() or self.isMinimized() or self.frame_pending:
            return
        self._frame_presented = True
        callback, self._after_frame = self._after_frame, None
        if callback is not None:
            callback()

    def _commit_presentation(self, rect: QRect, needs_present: bool) -> None:
        old_geometry = self.geometry()
        geometry_changed = rect != old_geometry
        size_changed = rect.size() != old_geometry.size()
        if geometry_changed and size_changed and needs_present:
            self._present_layered_geometry_atomic(rect)
        self._suppress_resize_present = True
        try:
            self._apply_geometry(rect)
        finally:
            self._suppress_resize_present = False
        if needs_present:
            self._force_next_repaint = geometry_changed and size_changed
            try:
                self._present_current_frame()
            finally:
                self._force_next_repaint = False
        elif geometry_changed and self.hardware_accelerated and self.isVisible():
            self._dcomp.sync_geometry(visible=True)
        if geometry_changed or needs_present:
            self.input_geometry_changed.emit(self.instance_id)

    def flush_opening_pose(self) -> None:
        """Present frame zero before starting its clock, including during a phase handoff."""
        if self.presentation_active:
            rect, self._tick_geometry = self._tick_geometry, None
            dirty, self._tick_needs_present = self._tick_needs_present, False
            try:
                self._commit_presentation(rect, dirty)
            finally:
                self._tick_geometry = self.geometry()
            if not dirty:
                return
        if self.isVisible() and not self.hardware_accelerated and not self._actor_footprint:
            self.repaint()

    def pet_position(self) -> QPointF:
        """Return the body's global top-left position."""
        return self.body_global_rect().topLeft()

    def move_pet(self, position: QPointF) -> None:
        """Move the window so the body, rather than the union frame, reaches *position*."""
        target = QPointF(position) - self._scaled_body_rect.topLeft()
        rect = QRect(self._frame_geometry())
        rect.moveTopLeft(QPoint(round(target.x()), round(target.y())))
        self._apply_geometry(rect)

    def pet_size(self) -> QSizeF:
        """Return the scaled body size."""
        return self._scaled_body_rect.size()

    def body_global_rect(self) -> QRectF:
        """Return the scaled body bounds in global coordinates."""
        origin = self._frame_geometry().topLeft()
        return self._scaled_body_rect.translated(float(origin.x()), float(origin.y()))

    def visible_body_global_rect(self) -> QRectF:
        """Return a stable, form-canonical opaque body box anchored to the character's head crown.

        Uses the active form's idle pose (never per-frame VFX, sleeve sway, or
        flight/burst bounds) so subtitles stay fixed cleanly above the head
        without jittering or dropping during animations.
        """
        body = self.body_global_rect()
        frame = self._current_frame
        if frame is None or body.isEmpty():
            return body
        top_ratio, bottom_ratio = self._canonical_vertical_ratios(frame)
        height = max(1.0, (bottom_ratio - top_ratio) * body.height())
        return QRectF(body.left(), body.top() + top_ratio * body.height(), body.width(), height)

    def _canonical_vertical_ratios(self, frame: RenderedFrame) -> tuple[float, float]:
        """Compute and cache (head_top_ratio, body_bottom_ratio) for the active form's idle pose."""
        catalog = self._catalog
        identity = frame.action_identity
        action = identity[1] if len(identity) > 1 else None
        form_key = self.body_hit_context()[1] if self.body_hit_context is not None else self._last_form_key
        if action is not None and hasattr(catalog, "action_ids") and action in catalog.action_ids:
            resolved_form = catalog.form_for_action(action, form_key)
            if resolved_form is not None:
                form_key = resolved_form
                self._last_form_key = resolved_form
        if form_key is not None and hasattr(catalog, "idle_action_for"):
            try:
                idle_action = catalog.idle_action_for(form_key)
            except (KeyError, ValueError):
                idle_action = catalog.idle_action
        else:
            idle_action = getattr(catalog, "idle_action", ActionId.IDLE)
        cache_key = (getattr(catalog, "pet_id", ""), idle_action)
        cached = self._form_head_ratios.get(cache_key)
        if cached is not None:
            return cached
        sample: QImage | None = None
        if action == idle_action and not frame.body_image.isNull():
            sample = frame.body_image
        elif hasattr(catalog, "cached_rendered_frame"):
            idle_frame = catalog.cached_rendered_frame(idle_action, 0)
            if idle_frame is not None:
                sample = idle_frame.body_image
        if sample is None:
            return (0.0, 1.0)
        ratios = self._measure_vertical_opaque_ratios(sample)
        if ratios is None:
            return (0.0, 1.0)
        self._form_head_ratios[cache_key] = ratios
        return ratios

    @staticmethod
    def _measure_vertical_opaque_ratios(img: QImage) -> tuple[float, float] | None:
        """Measure normalized (top, bottom) opaque vertical bounds (pure Qt, zero numpy)."""
        if img.isNull() or img.width() <= 0 or img.height() <= 0:
            return None
        thumb_h = min(128, img.height())
        thumb = (
            img.scaledToHeight(thumb_h, Qt.TransformationMode.FastTransformation)
            if img.height() > thumb_h
            else img
        )
        if thumb.format() not in (
            QImage.Format.Format_ARGB32_Premultiplied,
            QImage.Format.Format_ARGB32,
        ):
            thumb = thumb.convertToFormat(QImage.Format.Format_ARGB32)
        tw, th = thumb.width(), thumb.height()
        if tw <= 0 or th <= 0:
            return None
        stride = thumb.bytesPerLine()
        raw = bytes(thumb.constBits())
        min_y, max_y = th, -1
        for y in range(th):
            row_start = y * stride
            alphas = raw[row_start + 3 : row_start + tw * 4 : 4]
            if max(alphas, default=0) > 24:
                if y < min_y:
                    min_y = y
                max_y = y
        if max_y < min_y:
            return None
        return (min_y / th, (max_y + 1) / th)

    def body_hit_test(self, local_position: QPointF) -> bool:
        """Return whether *local_position* touches an opaque body pixel."""
        return self._body_display_pixel(local_position) is not None

    def _body_display_pixel(self, local_position: QPointF) -> tuple[int, int] | None:
        frame = self._current_frame
        if self._closing or frame is None:
            return None
        actor = self._scaled_body_rect
        if not (actor.left() <= local_position.x() < actor.right()
                and actor.top() <= local_position.y() < actor.bottom()):
            return None
        body = self._image_body_rect
        body_w, body_h = body.width(), body.height()
        if body_w <= 0 or body_h <= 0:
            return None
        u = (local_position.x() - body.x()) / body_w
        v = (local_position.y() - body.y()) / body_h
        image = self._scaled_image if self._actor_footprint and frame.image is frame.body_image else frame.body_image
        if not (0 <= u < 1 and 0 <= v < 1) or image.isNull():
            return None
        width = image.width()
        x, y = int(u * width), int(v * image.height())
        source_x = width - 1 - x if frame.mirrored else x
        return (x, y) if image.pixelColor(source_x, y).alpha() > 0 else None

    def _capture_body_hit(self, position: QPointF, pixel: tuple[int, int]) -> BodyHit:
        frame = self._current_frame
        assert frame is not None
        identity = frame.action_identity
        action = identity[1] if len(identity) > 1 else None
        transition = action == "formTransitionEffect" or (
            isinstance(action, str) and self._catalog.is_form_transition_action(action)
        )
        generation, form_id = (
            self.body_hit_context() if self.body_hit_context is not None else (0, self._catalog.default_form)
        )
        if self._actor_footprint:
            actor = self._scaled_body_rect
            nx = (position.x() - actor.left()) / actor.width()
            ny = (position.y() - actor.top()) / actor.height()
            if frame.canonical_x_flipped:
                nx = 1 - nx
        else:
            x, y = pixel
            if frame.canonical_x_flipped:
                x = frame.body_image.width() - 1 - x
            nx = (x + 0.5) / frame.body_image.width()
            ny = (y + 0.5) / frame.body_image.height()
        return BodyHit(
            self.instance_id, generation, form_id, nx, ny,
            (position.x(), position.y()), zone_eligible=not transition,
        )

    def set_catalog(self, catalog: AnimationCatalog) -> None:
        """Replace the active catalog without recreating the window."""
        self.cancel_pending_click()
        self._discard_frame_presentation()
        self._surface_serial += 1
        session = self._render_session
        if session is None:
            self._clear_surface_cache()
        else:
            if self._surface_cache is not session.surface_cache:
                self._clear_surface_cache()
            revision = catalog.pack_revision
            if revision is None:
                revision = session.resources.bind_catalog(catalog)
            self._surface_cache = (
                session.surface_cache if revision == session.revision else ScopedSurfaceCache(session.resources, revision)
            )
        self._catalog = catalog
        self._actor_footprint = False
        self._preview_base_image = None
        self._form_head_ratios.clear()
        self._last_form_key = None
        self._dcomp_presented_key = None

    def raise_(self) -> None:
        super().raise_()
        if self._dcomp is not None and self._dcomp.active and self.isVisible():
            self._dcomp.sync_geometry(visible=True, force_zorder=True)
        if self.isVisible():
            self.stacking_changed.emit(self.instance_id)

    def showEvent(self, event: QEvent) -> None:
        super().showEvent(event)
        if self._render_session is not None:
            self._render_session.set_visible(not self.isMinimized())
        if self._dcomp_eligible() and self._ensure_dcomp():
            if self._dcomp is not None:
                self._dcomp.sync_geometry(visible=True, force_zorder=True)
            if self._current_frame is not None and not self._scaled_image.isNull():
                self._present_current_frame()
        elif self._actor_footprint:
            self._sync_raster_input()
        self.stacking_changed.emit(self.instance_id)
        self.visual_visibility_changed.emit(not self.isMinimized())

    def hideEvent(self, event: QEvent) -> None:
        self._discard_frame_presentation()
        self._surface_serial += 1
        self._restore_raster_input()
        self.cancel_pending_click()
        self._cancel_pointer_capture()
        if self._render_session is not None:
            self._render_session.set_visible(False)
        self._dcomp_hit_timer.stop()
        if self._dcomp is not None and self._dcomp.active:
            self._dcomp.hide()
        super().hideEvent(event)
        self.visual_visibility_changed.emit(False)
        self.input_geometry_changed.emit(self.instance_id)

    def moveEvent(self, event: QEvent) -> None:
        super().moveEvent(event)
        if not self._suppress_resize_present:
            if self.hardware_accelerated and self.isVisible():
                self._dcomp.sync_geometry(visible=True)
            self.input_geometry_changed.emit(self.instance_id)

    def resizeEvent(self, event: QEvent) -> None:
        super().resizeEvent(event)
        if not self._suppress_resize_present and self.hardware_accelerated and self.isVisible():
            if self._current_frame is not None and not self._scaled_image.isNull():
                self._present_current_frame()
            else:
                self._dcomp.sync_geometry(visible=True)

    def closeEvent(self, event: QEvent) -> None:
        already_closing = self._closing
        self._restore_raster_input()
        self.begin_close()
        self._teardown_dcomp(permanent=False)
        super().closeEvent(event)
        if not already_closing and event.isAccepted():
            self.close_requested.emit(self.instance_id)

    def nativeEvent(self, event_type: QByteArray, message: int) -> tuple[bool, int]:
        if sys.platform == "win32" and event_type == b"windows_generic_MSG":
            native = wintypes.MSG.from_address(int(message))
            if native.message in (_WM_LBUTTONDOWN, _WM_LBUTTONDBLCLK):
                self._native_left_up_pending = False
                self._queued_native_presses.append((native.time, False))
            elif native.message == _WM_LBUTTONUP:
                # QWindowsPointerHandler calls ReleaseCapture here, then queues
                # the Qt release. This gesture already has its button-up.
                self._native_left_up_pending = True
            elif native.message in (_WM_CAPTURECHANGED, _WM_CANCELMODE) and not self._native_left_up_pending:
                if self._queued_native_presses:
                    timestamp, _ = self._queued_native_presses[-1]
                    self._queued_native_presses[-1] = (timestamp, True)
                else:
                    self._cancel_pointer_capture()
            elif (
                native.message == _WM_NCHITTEST
                and not self.hardware_accelerated
                and self._pending_press_offset is None
            ):
                # Win32 supplies signed physical desktop coordinates in the message.
                point = wintypes.POINT(
                    ctypes.c_short(native.lParam & 0xffff).value,
                    ctypes.c_short((native.lParam >> 16) & 0xffff).value,
                )
                if _screen_to_client(native.hWnd, ctypes.byref(point)):
                    dpr = self.devicePixelRatioF()
                    if not self.body_hit_test(QPointF(point.x / dpr, point.y / dpr)):
                        # Forward to underlying windows on this GUI thread, including other pets.
                        return True, _HTTRANSPARENT
        return super().nativeEvent(event_type, message)

    def event(self, event: QEvent) -> bool:
        if (event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                and event.button() == Qt.MouseButton.LeftButton and event.spontaneous()
                and self._native_press_was_cancelled(event)):
            event.accept()
            return True
        result = super().event(event)
        if event.type() == QEvent.Type.WindowActivate:
            self.stacking_changed.emit(self.instance_id)
        elif event.type() in (QEvent.Type.UngrabMouse, QEvent.Type.WindowDeactivate):
            self._cancel_pointer_capture()
        elif event.type() == QEvent.Type.WindowStateChange:
            visible = self.isVisible() and not self.isMinimized()
            if self.isMinimized():
                self._discard_frame_presentation()
                self.cancel_pending_click()
                self._cancel_pointer_capture()
            if self._render_session is not None:
                self._render_session.set_visible(visible)
            self.visual_visibility_changed.emit(visible)
            self.input_geometry_changed.emit(self.instance_id)
        elif event.type() == QEvent.Type.DevicePixelRatioChange:
            if self._render_session is not None:
                self.device_pixel_ratio_changed.emit()
            elif self._current_frame is not None:
                self._standalone_dpr_change(self._current_frame)
        return result

    def _native_press_was_cancelled(self, event: QMouseEvent) -> bool:
        # Qt can queue several native gestures in one batch, even in the same
        # millisecond. Match in order, discarding older presses routed elsewhere.
        while self._queued_native_presses:
            timestamp, cancelled = self._queued_native_presses[0]
            elapsed = ctypes.c_int32(event.timestamp() - timestamp).value
            if elapsed < 0:
                break
            self._queued_native_presses.popleft()
            if elapsed == 0:
                return cancelled
        return False

    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        if self._current_frame is None or self._scaled_image.isNull():
            return
        if self.hardware_accelerated:
            key = self._dcomp_frame_key()
            if key is not None and key != self._dcomp_presented_key:
                self._present_current_frame()
            return
        painter = QPainter(self)
        if not painter.isActive():
            return
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        mirrored = bool(getattr(self._current_frame, "mirrored", False))
        surface_size = self._scaled_image.deviceIndependentSize()
        if (
            abs(surface_size.width() - self.width()) < 1
            and abs(surface_size.height() - self.height()) < 1
        ):
            if mirrored:
                painter.translate(surface_size.width(), 0.0)
                painter.scale(-1.0, 1.0)
            painter.drawImage(QPoint(0, 0), self._scaled_image)
        else:
            if mirrored:
                painter.translate(float(self.width()), 0.0)
                painter.scale(-1.0, 1.0)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawImage(QRectF(self.rect()), self._scaled_image)
        if painter.end():
            self._finish_frame_presentation()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.cancel_pending_click()
            self._clear_drag_state()
            if self.body_hit_test(event.position()):
                self.action_requested.emit(ActionId.JUMP)
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            position = event.position()
            pixel = self._body_display_pixel(position)
            if pixel is not None:
                self._pressed_body_hit = self._capture_body_hit(position, pixel)
                self._pending_press_position = QPointF(event.globalPosition())
                self._pending_press_offset = position - self._scaled_body_rect.topLeft()
                self._drag_active = False
                self.body_pressed.emit()
                event.accept()
                return
        if (
            event.button() == Qt.MouseButton.MiddleButton
            and self.body_hit_test(event.position())
        ):
            self.cancel_pending_click()
            self.action_requested.emit(ActionId.RANDOM)
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton:
            self.cancel_pending_click()
            if self.body_hit_test(event.position()):
                self.body_pressed.emit()
                self.menu_requested.emit(event.globalPosition().toPoint())
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        self.input_geometry_changed.emit(self.instance_id)
        offset = self._pending_press_offset
        press_position = self._pending_press_position
        if offset is not None and press_position is not None:
            if not event.buttons() & Qt.MouseButton.LeftButton:
                self._cancel_pointer_capture()
                super().mouseMoveEvent(event)
                return
            if not self._drag_active:
                # The window itself can move under a stationary pointer.
                movement = event.globalPosition() - press_position
                threshold = QGuiApplication.styleHints().startDragDistance()
                if movement.manhattanLength() < threshold:
                    event.accept()
                    return
                self._drag_active = True
                self.cancel_pending_click()
                self.drag_started.emit()
                if self.active_drag_press is not press_position:
                    event.accept()
                    return
            target = (event.globalPosition() - offset).toPoint()
            self.drag_moved.emit(target)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        super().leaveEvent(event)
        self.input_geometry_changed.emit(self.instance_id)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and not self._queued_native_presses:
            self._native_left_up_pending = False
        offset = self._pending_press_offset
        if event.button() == Qt.MouseButton.LeftButton and offset is not None:
            was_dragging = self._drag_active
            target = (event.globalPosition() - offset).toPoint() if was_dragging else None
            hit = self._pressed_body_hit
            self._clear_drag_state()
            if target is not None:
                self.drag_finished.emit(target)
            elif hit is not None:
                self._pending_body_hit = hit
                self._single_click_timer.start(
                    QGuiApplication.styleHints().mouseDoubleClickInterval()
                )
                self.body_released.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _cancel_pointer_capture(self) -> None:
        if self._pending_press_offset is None:
            return
        was_dragging = self._drag_active
        self._clear_drag_state()
        if self.hardware_accelerated:
            self._sync_dcomp_click_through()
        else:
            self._sync_raster_input()
        if was_dragging:
            self.drag_cancelled.emit()

    def _clear_drag_state(self) -> None:
        self._pending_press_offset = None
        self._pending_press_position = None
        self._pressed_body_hit = None
        self._drag_active = False

    def _scaled_anchor(self) -> QPoint:
        assert self._current_frame is not None
        scale = (self._scale_percent / 100.0) / max(1.0, float(self._current_frame.pixel_ratio))
        return QPoint(
            round(self._current_frame.anchor.x() * scale),
            round(self._current_frame.anchor.y() * scale),
        )
