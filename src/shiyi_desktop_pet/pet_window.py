"""Transparent, alpha-shaped widget used to render and interact with the pet."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
import ctypes
from ctypes import wintypes
from dataclasses import replace
import logging
import math
import sys
from functools import partial
from time import monotonic, perf_counter_ns
from typing import TYPE_CHECKING

from PySide6.QtCore import (
    QByteArray, QEvent, QMetaMethod, QPoint, QPointF, QRect, QRectF, QSizeF, QThreadPool, QTimer, Qt, Signal,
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

from ._animation_atlas import AtlasCacheMiss, AtlasFrameError, cached_atlas_reads
from ._dcomp_presenter import DCompPresenter
from ._video_native import device_lost
from .animation_catalog import AnimationCatalog
from .async_preloader import PreloadCancelled, SurfaceCache, scale_surface, surface_sizes, window_mask_image
from .hardware_capabilities import DEFAULT_VIDEO_BREAKER, prewarm_hardware_capabilities
from .hit_zones import BodyHit
from .render_resources import DecodeSession, ScopedSurfaceCache
from .models import ActionId, ActionKey, ActionRole, RenderedFrame, VideoAtlasDefinition

if TYPE_CHECKING:
    from threading import Thread

    from ._dcomp_idle import IdleAtlas, IdleClock, IdlePose
    from .async_preloader import AsyncAtlasPreloader
    from ._idle_primer import StripPrimer
    from ._video_playback import BufferedPoses, VideoPlayback

_LOGGER = logging.getLogger(__name__)
_WM_CANCELMODE = 0x001F
_WM_SETTINGCHANGE = 0x001A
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


class LayeredTransitionBuffer:
    """One reusable top-down Win32 bitmap per visible raster window."""

    # A 4480×2520 transition takes ~43 MiB. Larger one-offs are not retained.
    MAX_RETAINED_BYTES = 64 * 1024 * 1024

    def __init__(self) -> None:
        self.dc = self.bitmap = self._old_object = None
        self.width = self.height = 0
        self.bits = 0

    def release(self) -> None:
        if self.dc and self._old_object:
            _select_object(self.dc, self._old_object)
        if self.bitmap:
            _delete_object(self.bitmap)
        if self.dc:
            _delete_dc(self.dc)
        self.dc = self.bitmap = self._old_object = None
        self.width = self.height = self.bits = 0

    def ensure(self, screen_dc: int, width: int, height: int) -> bool:
        if self.dc and width <= self.width and height <= self.height:
            return True
        self.release()
        self.dc = _create_compatible_dc(screen_dc)
        if not self.dc:
            return False
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = _BI_RGB
        bits = ctypes.c_void_p()
        self.bitmap = _create_dib_section(
            self.dc, ctypes.byref(bmi), _DIB_RGB_COLORS, ctypes.byref(bits), None, 0
        )
        if self.bitmap and bits.value:
            self._old_object = _select_object(self.dc, self.bitmap)
            if self._old_object:
                self.bits = bits.value
                self.width, self.height = width, height
                return True
        self.release()
        return False

    def paint(self, src: QImage, phys_w: int, phys_h: int, surface_w: int, mirrored: bool) -> bool:
        stride = self.width * 4
        buf = (ctypes.c_ubyte * (stride * phys_h)).from_address(self.bits)
        dib = QImage(buf, surface_w, phys_h, stride, QImage.Format.Format_ARGB32_Premultiplied)
        painter = QPainter(dib)
        if not painter.isActive():
            return False
        try:
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            if surface_w > phys_w:
                painter.fillRect(phys_w, 0, surface_w - phys_w, phys_h, Qt.GlobalColor.transparent)
            if mirrored:
                painter.translate(float(phys_w), 0.0)
                painter.scale(-1.0, 1.0)
            if (src.width(), src.height()) != (phys_w, phys_h):
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            # Explicit pixel rectangles bypass the source DPR without detaching it.
            painter.drawImage(QRectF(0, 0, phys_w, phys_h), src, QRectF(0, 0, src.width(), src.height()))
        finally:
            painted = painter.end()
        return painted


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
    buffer: LayeredTransitionBuffer | None = None,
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
        if buffer is not None:
            buffer.release()
        return False
    if not (_get_exstyle(hwnd, -20) & _WS_EX_LAYERED):
        if buffer is not None:
            buffer.release()
        return False
    screen_dc = _get_dc(None)
    if not screen_dc:
        if buffer is not None:
            buffer.release()
        return False
    target = buffer or LayeredTransitionBuffer()
    presented = False
    try:
        if not target.ensure(screen_dc, surface_w, phys_h):
            return False
        if not target.paint(image, phys_w, phys_h, surface_w, mirrored):
            return False
        pt_dst = wintypes.POINT(phys_x, phys_y)
        sz_dst = wintypes.SIZE(surface_w, phys_h)
        pt_src = wintypes.POINT(0, 0)
        blend = _BLENDFUNCTION(_AC_SRC_OVER, 0, 255, _AC_SRC_ALPHA)
        presented = bool(
            _update_layered_window(
                hwnd,
                screen_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(sz_dst),
                target.dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                _ULW_ALPHA,
            )
        )
        return presented
    finally:
        if not presented or buffer is None or target.width * target.height * 4 > target.MAX_RETAINED_BYTES:
            target.release()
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
    body_anchor_changed = Signal()
    click_preview_requested = Signal(object)
    click_preview_cancelled = Signal()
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
    environment_changed = Signal()
    video_frame_available = Signal()
    # A connected preloader owns cold recovery for the supplied RenderedFrame.
    # Without a receiver, queue one local recovery at a time.
    fallback_frame_needed = Signal(object)
    _standalone_surface_ready = Signal(int, object, object)
    _fallback_surface_ready = Signal(int, object, object)
    _video_ready = Signal(object)

    def __init__(
        self,
        catalog: AnimationCatalog,
        parent: QWidget | None = None,
        *,
        instance_id: str = "main",
        use_window_mask: bool = True,
        enable_dcomp: bool = False,
        video_decode_mode: str = "auto",
        decode_session: DecodeSession | None = None,
    ) -> None:
        super().__init__(parent)
        prewarm_hardware_capabilities(video=enable_dcomp and video_decode_mode == "auto" and catalog.has_video)
        self.instance_id = instance_id
        self._closing = False
        self._catalog = catalog
        self._use_window_mask = bool(use_window_mask)
        self._enable_dcomp = bool(enable_dcomp)
        self._dcomp: DCompPresenter | None = None
        self._video_decode_mode = video_decode_mode
        self._video: VideoPlayback | None = None
        self._click_video: VideoPlayback | None = None
        self._click_sheet_action: ActionKey | None = None
        self._video_device_generation = 0
        self._failed_video_assets: set[VideoAtlasDefinition] = set()
        self._video_retry_after = 0.0
        self._retiring_video: VideoPlayback | None = None
        self._retiring_videos: list[VideoPlayback] = []
        self._waiting_video: VideoAtlasDefinition | None = None
        self._video_opening_target: tuple[VideoAtlasDefinition, int] | None = None
        self._video_pose_target: tuple[VideoAtlasDefinition, int] | None = None
        self._video_hit = None
        self._presented_video_hit = None
        self._idle_pose: IdlePose | None = None
        self._pose_source = None
        self._pose_frames: dict[int, RenderedFrame] = {}
        self._strip_primer: StripPrimer | None = None
        self._graphics_retirement: Thread | None = None
        self._video_ready.connect(self._on_video_ready, Qt.ConnectionType.QueuedConnection)
        self._dcomp_hwnd: int = 0
        self._dcomp_phys_offset = QPoint()
        self._dcomp_failed = False
        self._last_dcomp_hresult: int | None = None
        self._raster_transparent_hwnd = 0
        self._dcomp_presented_key: tuple[object, ...] | None = None
        self._fallback_serial: int | None = None
        self._fallback_running = False
        self._current_frame: RenderedFrame | None = None
        self._exact_origin: QPointF | None = None
        self._tick_geometry: QRect | None = None
        self._tick_needs_present = False
        self._presented_serial = -1
        self._transition_buffer = LayeredTransitionBuffer()
        self.destroyed.connect(self._transition_buffer.release)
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
        self._geometry_dpr = 0.0
        self._geometry_size = None
        self._anchor_dirty = False
        self._form_head_ratios: dict[tuple[str, object], tuple[float, float]] = {}
        self._last_form_key: str | None = None
        self._scale_percent = 100
        self._scale_preview = False
        self._surface_serial = 0
        self._standalone_surface_ready.connect(self._accept_standalone_surface, Qt.ConnectionType.QueuedConnection)
        self._fallback_surface_ready.connect(self._accept_fallback_surface, Qt.ConnectionType.QueuedConnection)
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
        self._press_feedback = False
        self._previous_cursor: QCursor | None = None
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
    def scale_preview_active(self) -> bool:
        return self._scale_preview

    @property
    def surface_serial(self) -> int:
        return self._surface_serial

    @property
    def uses_window_mask(self) -> bool:
        return self._use_window_mask

    @property
    def hardware_accelerated(self) -> bool:
        return self._dcomp is not None and self._dcomp.active

    @property
    def video_hw_active(self) -> bool:
        return bool(self._video is not None and self.isVisible() and not self.isMinimized()
                    and self.hardware_accelerated and getattr(self._dcomp, "video_active", False))

    def set_video_decode_mode(self, mode: str) -> None:
        if mode == self._video_decode_mode:
            return
        self._video_decode_mode = mode
        if mode == "auto" and self._enable_dcomp and self._catalog.has_video:
            prewarm_hardware_capabilities(video=True)
        self._failed_video_assets.clear()
        self._video_retry_after = 0.0
        redraw = (self._current_frame is not None and getattr(self._catalog, "has_video", False)
                  and self.isVisible() and not self._is_media_blocked())
        # Repainting the last UI sample can rewind a compositor loop that
        # has already advanced. Keep it until the next exact replacement.
        resumed = None
        if (redraw and self._video_opening_target is None and self.hardware_accelerated
                and hasattr(self._dcomp, "cancel_idle_decoder") and self._dcomp.cancel_idle_decoder()):
            resumed = self._retained_loop()
        moving = resumed is not None or (redraw and not self._scale_preview and self._video_opening_target is None
                  and self.hardware_accelerated and not self.isMinimized()
                  and self._dcomp_presented_key == self._dcomp_frame_key()
                  and hasattr(self._dcomp, "continue_until_redraw")
                  and self._dcomp.continue_until_redraw(self._current_frame))
        # With a hidden window the current pixels are still attached. Defer
        # retiring them until the new reader can actually start on show.
        retained = (not self.isVisible() and self._video_opening_target is None
                    and self._retained_loop() is not None)
        self.release_video(keep_hit=redraw or retained, retire_idle=not (moving or retained))
        if resumed is not None and resumed.video is not None and mode == "auto":
            self._request_video(resumed.key[0][1], resumed.index_now())
        elif redraw and not moving:
            self._present_current_frame()
        if mode == "webp_only":
            self._video_opening_target = None
            self.video_frame_available.emit()

    def release_video(self, *, keep_hit: bool = False, retire_idle: bool = False) -> None:
        self.cancel_click_video()
        self._idle_pose = None
        self._pose_source = None
        self._pose_frames.clear()
        if retire_idle and hasattr(self._dcomp, "retire_idle"):
            self._dcomp.retire_idle()
        # A matching repaint can lose its worker outside _on_video_ready. Finish
        # WebP recovery before waking the receiver, unless it cancels or already ran.
        opening = self._video_opening_target
        if opening is not None:
            QTimer.singleShot(0, self, lambda: self._wake_video_opening(opening))
        self._waiting_video = None
        self._video_pose_target = None
        if not keep_hit:
            self._presented_video_hit = None
        playback, self._video = self._video, None
        if playback is not None:
            self._retire_reader(playback)
            if not playback.finished:
                self._retiring_video = playback
        if self._video_hit is not None and not keep_hit:
            self._video_hit = None
            self._invalidate_video_input()

    def _retire_reader(self, playback: VideoPlayback) -> None:
        try:
            self.destroyed.disconnect(playback.close)
        except (RuntimeError, TypeError):
            pass
        playback.close()
        self._retiring_videos = [p for p in self._retiring_videos if not p.finished]
        if not playback.finished:
            self._retiring_videos.append(playback)

    def cancel_click_video(self) -> None:
        self._click_sheet_action = None
        playback, self._click_video = self._click_video, None
        if playback is not None:
            self._retire_reader(playback)
            if hasattr(self._dcomp, "discard_preview"):
                self._dcomp.discard_preview()

    def warm_click_video(self, action: ActionKey) -> None:
        """Only a complete, playing idle sheet can spare a reader for the pending click."""
        live = self._video
        atlas = getattr(self._dcomp, "_idle_atlas", None)
        if (not self.body_click_pending or self._click_video is not None or self._scale_preview
                or self._video_opening_target is not None or self._video_pose_target is not None
                or live is None or live.finished or live.buffered is not None
                or atlas is None or not atlas.active or not atlas.complete or atlas.retired
                or atlas.video is not live.video or not self._valid_video_output(live, live.video)
                or any(not p.finished for p in self._retiring_videos)
                or self._catalog.is_wide_action(action)):
            return
        source = self._catalog.video_cell(action, 0)
        if source is None or (source[0] is live.video and live.has_ready(source[1])):
            return
        from ._video_playback import VideoPlayback

        try:
            self._click_video = VideoPlayback(
                source[0], live.device, source[1], self._video_decode_mode, self._render_session,
                self._video_ready.emit, speculative=True,
            )
            self.destroyed.connect(self._click_video.close)
            self._click_sheet_action = action
        except Exception:
            self.cancel_click_video()
            _LOGGER.debug("Click prefetch unavailable", exc_info=True)

    def _take_click_video(self, source: tuple[VideoAtlasDefinition, int]) -> None:
        preview, live = self._click_video, self._video
        if (preview is None or live is None or live.finished or not self._dispatching_single_click
                or self._video_opening_target is not None or self._video_pose_target is not None
                or preview.video is not source[0] or preview.target != source[1]
                or preview.finished or preview.mask is None or preview.mask_failed
                or preview.device != live.device or not self._valid_video_output(live, preview.video)
                or not preview.has_ready(source[1]) or not preview.request(source[1])):
            return
        # Consume only after an exact claim. Normal cancellation still closes
        # mismatches, and all other intents leave the foreground reader alone.
        self._click_video = None
        self.release_video(keep_hit=True)
        self._video = preview

    def confirmed_click_clock(self, action: ActionKey, quality: str, stretch: float) -> IdleClock | None:
        """Let a confirmed single click display the prepared sequence from cell zero."""
        if not self._dispatching_single_click or self._video is None or self._scale_preview:
            return None
        atlas = getattr(self._dcomp, "_saved_idle", None)
        if (atlas is None or atlas.preview is None or atlas.retired or atlas.video is not self._video.video
                or atlas.key[0] != (self._catalog.pet_id, action, quality) or atlas.first != self._video.target
                or atlas.prefix() < 4):
            return None
        from ._dcomp_idle import IdleClock

        return IdleClock(0., stretch, 0, perf_counter_ns(), start_on_commit=True)

    def confirmed_click_delay_ms(self, action: ActionKey) -> int:
        """Account for the first compositor interval before starting the action clock."""
        atlas = getattr(self._dcomp, "_idle_atlas", None)
        if (not self._dispatching_single_click or atlas is None or not atlas.active or atlas.retired
                or atlas.clock is None or not atlas.clock.start_on_commit or atlas.key[0][1] != action):
            return 0
        return max(0, round((atlas.clock.start_ns - perf_counter_ns()) / 1_000_000))

    def wait_for_video_workers(self, deadline: float | None = None) -> bool:
        """Wait for video and graphics releases against one monotonic deadline."""
        if deadline is None:
            deadline = monotonic() + 0.35
        self.release_video()
        strip = self._strip_primer
        if strip is not None:
            strip.cancel()
            strip.join(max(0.0, deadline - monotonic()))
            if not strip.is_alive():
                self._strip_primer = None
        workers = [p for p in self._retiring_videos if not p.finished]
        if self._retiring_video is not None and not self._retiring_video.finished and self._retiring_video not in workers:
            workers.append(self._retiring_video)
        all_done = self._strip_primer is None
        for playback in workers:
            timeout = max(0.0, deadline - monotonic())
            if not playback.join(timeout=timeout):
                all_done = False
        self._retiring_videos = [p for p in self._retiring_videos if not p.finished]
        if self._retiring_video is not None and self._retiring_video.finished:
            self._retiring_video = None
        graphics = self._graphics_retirement
        if graphics is not None:
            graphics.join(max(0., deadline - monotonic()))
            if graphics.is_alive():
                return False
            self._graphics_retirement = None
        return all_done

    def _invalidate_video_input(self) -> None:
        # A late decoder result can change alpha under a stationary cursor without
        # changing the pose, scale or geometry used to deduplicate hover samples.
        self._surface_serial += 1
        if self.isVisible() and not self._closing:
            self.input_geometry_changed.emit(self.instance_id)

    def _retire_failed_video(self, playback: VideoPlayback) -> None:
        if playback.failed_video is not None:
            self._failed_video_assets.add(playback.failed_video)
        lost = playback.lost_device
        self.release_video(keep_hit=True)
        if lost:
            self._recover_video_device()

    def _recover_video_device(self) -> None:
        # A replacement can itself be removed. Don't recreate a device on
        # every animation tick during a sustained driver reset.
        self._video_retry_after = monotonic() + 0.5
        self._dcomp_presented_key = None
        if self._dcomp is not None and hasattr(self._dcomp, "recover_video_device"):
            try:
                self._dcomp.recover_video_device()
            except Exception:
                self._teardown_dcomp(permanent=True)

    def _claim_video(self, action: ActionKey, index: int, cell: int, *, wide_window: int) -> bool:
        definition = self._catalog.definition(action)
        loop = None
        wide_end = None
        # A remapped pose may skip or repeat source cells. Motion clips can
        # hand off to an adjacent landing clip instead of looping.
        if (definition.role is ActionRole.IDLE and definition.spec.loops is None
                and definition.layers[0].frame_map is None):
            first = cell - index
            loop = first, first + definition.spec.frame_count
        elif (wide_window and definition.role is ActionRole.INTERACTION and definition.spec.loops == 1
                and not definition.spec.hold_ms and definition.layers[0].frame_map is None):
            wide_end = cell + min(wide_window, definition.spec.frame_count - index)
        return self._video.request(cell, loop=loop, wide_end=wide_end)

    def _request_video(self, action: ActionKey, index: int, *, wide_window: int = 0) -> bool:
        presenter = self._dcomp
        if (self._video_decode_mode == "webp_only" or self._closing or not self.hardware_accelerated
                or not getattr(presenter, "video_support_enabled", False)
                or not self.isVisible() or self.isMinimized() or self._is_media_blocked()):
            return False
        source = self._catalog.video_cell(action, index)
        if source is None:
            return False
        video, cell = source
        if self._video is not None and self._video.finished:
            self._retire_failed_video(self._video)
            return False
        if video in self._failed_video_assets or monotonic() < self._video_retry_after:
            return False
        try:
            device = presenter.d3d_device
            generation = getattr(presenter, "device_generation", 0)
            if DEFAULT_VIDEO_BREAKER.is_tripped(video.codec, device=device):
                return False
            if self._video is not None and (
                self._video.device != device or self._video_device_generation != generation
            ):
                self.release_video(keep_hit=True)
            if self._video is not None and self._video.video == video:
                # The pose claim and its presentation share a live worker and
                # device. Never reprobe or claim the same sample twice.
                if self._video.index == cell == self._video.target and self._video.frame is not None:
                    return True
                return self._claim_video(action, index, cell, wide_window=wide_window)
            from . import _video_playback as _vp_mod

            if not _vp_mod.can_use_hardware_video(
                video.codec, video.bit_depth, decode_mode=self._video_decode_mode, d3d_device=device,
            ):
                return False
            if self._video is not None:
                outgoing = None
                previous = self._current_frame
                if (index == 0 and previous is not None and self.video_hw_active
                        and self._catalog.is_wide_action(action)
                        and self._video_source(previous) == (self._video.video, self._video.index)
                        and self._catalog.definition(previous.identity[1]).role is ActionRole.IDLE):
                    outgoing = previous.identity[1]
                if not self._video.switch(
                    video, cell, self._video_decode_mode, self._render_session, outgoing=outgoing,
                ):
                    self.release_video(keep_hit=True)
            if self._video is None:
                VideoPlayback = _vp_mod.VideoPlayback

                # The previous pose can still be visible until the next tick commits.
                self.release_video(keep_hit=True)
                # ReadSample can still be in flight. Let WebP cover the handoff
                # rather than piling up background decoders during rapid changes.
                if self._retiring_video is not None and not self._retiring_video.finished:
                    self._waiting_video = video
                    return False
                self._retiring_video = None
                self._video = VideoPlayback(
                    video, device, cell, self._video_decode_mode, self._render_session, self._video_ready.emit,
                )
                self._video_device_generation = generation
                self.destroyed.connect(self._video.close)
            return self._claim_video(action, index, cell, wide_window=wide_window)
        except Exception as exc:
            self._video_retry_after = monotonic() + 0.5
            self.release_video(keep_hit=True)
            if device_lost(exc):
                self._recover_video_device()
            _LOGGER.warning("Video atlas initialization failed, using WebP: %s", exc)
            return False

    def can_use_video_opening(self, action: ActionKey, index: int = 0) -> bool:
        """Return whether *action* can open directly on GPU video without WebP strip warming."""
        presenter = self._dcomp
        if (self._video_decode_mode == "webp_only" or self._closing or not self.hardware_accelerated
                or not getattr(presenter, "video_support_enabled", False)
                or not self.isVisible() or self.isMinimized() or self._is_media_blocked()
                or not getattr(self._catalog, "has_video", False)):
            return False
        source = self._catalog.video_cell(action, index)
        if source is None:
            return False
        video, _ = source
        if video.hitmask_path is None or video in self._failed_video_assets or monotonic() < self._video_retry_after:
            return False
        from .hardware_capabilities import can_use_hardware_video

        return can_use_hardware_video(
            video.codec, video.bit_depth, decode_mode=self._video_decode_mode, d3d_device=presenter.d3d_device,
        )

    def cancel_video_opening(self, *, keep_reader: bool = False) -> None:
        target = self._video_opening_target
        self._video_opening_target = None
        if self._video_pose_target == target:
            self._video_pose_target = None
        if not keep_reader and self._video is not None and target == (self._video.video, self._video.target):
            current = self._video_source(self._current_frame) if self._current_frame is not None else None
            if current != (self._video.video, self._video.index):
                self.release_video(keep_hit=True)

    def prepare_video_opening(self, action: ActionKey, index: int, quality: str) -> tuple[bool, RenderedFrame | None]:
        """Claim an opening pose on GPU video so WebP prefix strips do not decode unnecessarily."""
        if not self.can_use_video_opening(action, index):
            return False, None
        source = self._catalog.video_cell(action, index)
        if source is None:
            return False, None
        if self._click_video is not None:
            self._take_click_video(source)
        pose = self.video_pose(action, index, quality, consume_opening=True)
        if pose is not None:
            return True, pose
        if source == self._video_opening_target:
            return True, None
        if source == self._video_pose_target:
            if not self.video_pending:
                self._video_pose_target = None
                return False, None
            # Keep a distinct reservation even when reopening the same atlas cell.
            self._video_opening_target = source[0], source[1]
            self._video_pose_target = None
            return True, None
        self._video_opening_target = None
        return False, None

    def is_video_opening_in_flight(self, action: ActionKey, index: int = 0) -> bool:
        source = self._catalog.video_cell(action, index)
        return bool(
            source is not None and source == self._video_opening_target
            and self._video is not None and not self._video.finished
            and not self._video.mask_failed
            and (self._video.video, self._video.target) == source and self._video_decode_mode != "webp_only"
        )

    def prepare_idle_return(self, action: ActionKey, index: int, idle: ActionKey) -> None:
        """Open idle early only if the decoder can retain every remaining action frame."""
        playback, previous = self._video, self._current_frame
        if (playback is None or previous is None or playback.buffered is not None
                or self._video_opening_target is not None or self._video_pose_target is not None
                or not self.video_hw_active or playback.mask is None or playback.overdue
                or self._video_source(previous) != (playback.video, playback.index)
                or previous.identity[1] != action or previous.identity[3] >= index):
            return
        definition = self._catalog.definition(action)
        spec = definition.spec
        if (definition.role is not ActionRole.INTERACTION or spec.loops != 1 or spec.hold_ms
                or not 0 <= index < spec.frame_count
                or definition.layers[0].frame_map is not None
                or spec.cycle_ms - spec.frame_start_ms(index) > 100
                or playback.device != self._dcomp.d3d_device
                or self._video_device_generation != getattr(self._dcomp, "device_generation", 0)
                or not self.can_use_video_opening(idle)):
            return
        target = self._catalog.video_cell(idle, 0)
        if target is None or target[0] == playback.video:
            return
        remaining = []
        for pose in range(index, spec.frame_count):
            source = self._catalog.video_cell(action, pose)
            if source is None or source[0] != playback.video:
                return
            remaining.append(source[1])
        # An incomplete tail leaves the current reader and its queue untouched.
        playback.switch(
            *target, self._video_decode_mode, self._render_session, outgoing=action, required=tuple(remaining),
        )

    def has_buffered_video(self, action: ActionKey) -> bool:
        buffered = getattr(self._video, "buffered", None)
        return buffered is not None and buffered.action == action

    def _valid_video_output(
        self, playback: VideoPlayback, video: VideoAtlasDefinition, *, cached: bool = False,
    ) -> bool:
        return (
            not playback.lost_device and not self._closing
            and self._video is playback and self.isVisible() and not self.isMinimized()
            and self.hardware_accelerated and (cached or getattr(self._dcomp, "video_active", False))
            and getattr(self._dcomp, "video_support_enabled", False)
            and not self._is_media_blocked() and self._video_decode_mode != "webp_only"
            and self._video_device_generation == getattr(self._dcomp, "device_generation", 0)
            and playback.device == self._dcomp.d3d_device
            and not DEFAULT_VIDEO_BREAKER.is_tripped(video.codec, device=playback.device)
        )

    def _buffered_video(
        self, action: ActionKey, source: tuple[VideoAtlasDefinition, int] | None,
    ) -> BufferedPoses | None:
        playback = self._video
        buffered = getattr(playback, "buffered", None)
        if (buffered is None or source is None or buffered.action != action or buffered.video != source[0]
                or source[1] not in buffered.frames or not self._valid_video_output(playback, buffered.video)):
            return None
        return buffered

    def buffered_video_pose(self, action: ActionKey, index: int, quality: str) -> RenderedFrame | None:
        """Never seek or wrap to a prefix while another atlas opens."""
        if self._buffered_video(action, self._catalog.video_cell(action, index)) is None:
            return None
        return self._catalog.make_strip_rendered_frame(action, index, quality, QImage())

    def reset_walk_sheets(self) -> None:
        if hasattr(self._dcomp, "clear_walk"):
            self._dcomp.clear_walk()

    def prepare_walk_sheet(self, action: ActionKey, quality: str) -> bool:
        """Prepare one optional movement clip. Return False only while another one fills."""
        current, catalog = self._video, self._catalog
        if (current is None or current.finished or self._video_decode_mode != "auto"
                or self._scale_preview or not self.video_hw_active or not hasattr(self._dcomp, "prepare_walk")):
            return True
        if self._dcomp.walk_pending():
            return False
        source = catalog.video_cell(action, 0)
        if source is None:
            return True
        video, first = source
        definition = catalog.definition(action)
        spec = definition.spec
        if (video in self._failed_video_assets or spec is None or spec.loops not in (None, 1)
                or definition.mirror_of is not None or spec.hold_ms or catalog.is_wide_action(action)
                or definition.role not in (ActionRole.MOVE, ActionRole.INTERACTION, ActionRole.BURST_MOVE)
                or len(definition.layers) != 1 or definition.layers[0].frame_map is not None
                or not 10 <= spec.frame_count <= 512 or video.fps <= 0
                or first < 0 or first + spec.frame_count > video.frame_count):
            return True
        from ._dcomp_idle import IdlePose

        frame = catalog.make_strip_rendered_frame(action, 0, quality, QImage())
        if frame.canonical_x_flipped:
            return True
        _, _, width, height = surface_sizes(frame, self._scale_percent, self.devicePixelRatioF())
        paired = {action: (spec, False)}
        for key in catalog.action_ids:
            left = catalog.definition(key)
            reflected = left.mirror_of == action
            # Some forms share one unreflected strip in both directions.
            shared = (definition.role is ActionRole.MOVE and left.mirror_of is None
                      and definition.direction == 1 and left.direction == -1)
            if ((reflected or shared) and left.role is definition.role and left.spec is not None
                    and replace(left.spec, movement=spec.movement) == spec
                    and left.layers == definition.layers and catalog.video_cell(left.action_id, 0) == source):
                paired[left.action_id] = (left.spec, reflected)
        self._dcomp.prepare_walk(IdlePose(
            frame, video, None, first, spec, (width, height), None,
            opacity=definition.layers[0].opacity_percent / 100,
        ), paired, current)
        return True

    def can_resume_idle(self, action: ActionKey, quality: str) -> bool:
        """Allow a form opening from an exact cached sheet without waiting for a seek."""
        return self._prepare_idle_pose(action, 0, quality, None) is not None

    def playing_cached_idle(self, action: ActionKey) -> bool:
        """The compositor can outlive a cancelled decoder and keep the old pose moving."""
        atlas = getattr(self._dcomp, "_idle_atlas", None)
        return bool(
            atlas is not None and atlas.active and atlas.clock is not None and not atlas.retired
            and atlas.key[0][1] == action
        )

    def covers_idle(self, action: ActionKey, quality: str, clock: IdleClock) -> bool:
        """A previous strip cell must not rewind a complete, clocked loop."""
        atlas = getattr(self._dcomp, "_idle_atlas", None)
        return bool(
            atlas is not None and atlas.active and atlas.complete and atlas.clock is clock
            and atlas.spec.loops is None and not atlas.motion
            and (not atlas.retired or atlas.decoder_until > monotonic())
            and atlas.key[0] == (self._catalog.pet_id, action, quality)
        )

    def wait_for_idle_video(self, action: ActionKey, index: int, quality: str, clock: IdleClock) -> bool:
        """Keep the WebP loop running until the new video and its input map agree."""
        atlas = getattr(self._dcomp, "_idle_atlas", None)
        if atlas is None:
            return False
        if not atlas.retired:
            # Closing a reader can take longer than a quick hide/show. Its
            # old target must never replace the sheet that kept advancing.
            return bool(self._video is None and atlas.video is not None and self._waiting_video is atlas.video
                        and self._video_decode_mode == "auto" and self._retiring_video is not None
                        and self.covers_idle(action, quality, clock) and self._retained_loop() is atlas)
        if (atlas.video is not None or not atlas.active or atlas.clock is None or atlas.decoder_until <= monotonic()
                or atlas.key[0] != (self._catalog.pet_id, action, quality)
                or self._video_decode_mode != "auto" or self._video_opening_target is not None
                or self._video_pose_target is not None or self._scale_preview
                or self._closing or self._is_media_blocked()):
            return False
        source = self._catalog.video_cell(action, index)
        if source is None or atlas.spec is not self._catalog.spec(action):
            return False
        video, cell = source
        playback = self._video
        if playback is None:
            self._request_video(action, index)
            playback = self._video
        if (playback is None or playback.video is not video or playback.finished or playback.mask_failed
                or not self._valid_video_output(playback, video, cached=True)):
            return False
        # Leave the foreground reader parked at a single exact sample. Seeking
        # to every new UI tick can indefinitely outrun a cold decoder.
        target = playback.target
        first = cell - index
        if not first <= target < first + atlas.spec.frame_count:
            return False
        if playback.index != target and not self._claim_video(action, target - first, target, wide_window=0):
            return True
        if playback.mask is None:
            return True
        pose = self._prepare_idle_pose(action, index, quality, clock, staging=True)
        return pose is not None and self._dcomp.stage_idle_decoder(pose)

    def _prepare_idle_pose(
        self, action: ActionKey, index: int, quality: str, clock: IdleClock | None, *, staging: bool = False,
        preview: VideoPlayback | None = None,
    ) -> IdlePose | None:
        playback = self._video
        if (playback is None or playback.finished or playback.mask_failed
                or self._scale_preview or not hasattr(self._dcomp, "can_play_idle")):
            return None
        source = self._catalog.video_cell(action, index)
        # A WebP fallback can be covering a complete GPU sheet while the reader
        # is late. Reusing those verified cells does not require a live video frame.
        if source is None or not self._valid_video_output(playback, source[0], cached=True):
            return None
        video, cell = source
        definition = self._catalog.definition(action)
        spec = definition.spec
        first = cell - index
        if spec is None:
            return None
        idle = definition.role is ActionRole.IDLE and spec.loops is None
        finite = ((clock is not None or preview is not None) and definition.role is ActionRole.INTERACTION and spec.loops == 1
                  and not spec.hold_ms and 160 <= spec.frame_count <= 512)
        movement_sheet = (self._dcomp.walk_for(action)
                          if not idle and hasattr(self._dcomp, "walk_for") else None)
        movement = movement_sheet is not None
        if (not (idle or finite or movement) or definition.layers[0].frame_map is not None
                or not (10 if movement else 22) <= spec.frame_count <= 512
                # For a completed movement pair the authored durations drive
                # the clock. The source FPS is used only to identify cells.
                or (not movement and video.fps < 48)
                or first < 0 or first + spec.frame_count > video.frame_count):
            return None
        if preview is not None:
            if (not finite or preview is not self._click_video or preview.video is not video or preview.finished
                    or preview.mask_failed or preview.lost_device or preview.device != playback.device
                    or preview.target != cell or preview.mask is None or not preview.has_ready(cell)):
                return None
            playback = preview
        live = (playback.video is video and playback.mask is not None and playback.buffered is None
                and (preview is not None or playback.index == playback.target))
        mask = playback.mask
        if not live:
            # The reader may still own the outgoing clip or be seeking to
            # idle. Only a fully published sheet can supply the input mask.
            atlas = getattr(self._dcomp, "_idle_atlas", None)
            if atlas is None or atlas.video is not video or (
                    atlas.spec is not spec and action not in getattr(atlas, "motion", ())):
                atlas = movement_sheet if movement else getattr(self._dcomp, "_saved_idle", None)
            if (atlas is None or atlas.video is not video or atlas.mask is None or not atlas.complete
                    or atlas.retired or video in self._failed_video_assets or monotonic() < self._video_retry_after):
                return None
            mask = atlas.mask
        from ._dcomp_idle import IdlePose

        # Only geometry and identity survive the next cycle. Never keep
        # sampled pixels, clocks, masks or a reader here.
        key = self._catalog, action, quality
        if key != self._pose_source:
            self._pose_source = key
            self._pose_frames.clear()
        frame = self._pose_frames.get(index)
        if frame is None:
            frame = self._catalog.make_strip_rendered_frame(action, index, quality, QImage())
            self._pose_frames[index] = frame
        _, _, width, height = surface_sizes(frame, self._scale_percent, self.devicePixelRatioF())
        pose = IdlePose(
            frame, video, mask, first, spec, (width, height), clock,
            prime=playback.prime_idle, opacity=definition.layers[0].opacity_percent / 100,
        )
        if preview is not None:
            return pose if live else None
        if staging:
            return pose if live and idle else None
        if (movement or not live or clock is None or not self.video_hw_active) and not self._dcomp.can_play_idle(pose):
            return None
        return pose

    def _park_idle_reader(self, action: ActionKey, pose: IdlePose) -> bool:
        """Retarget once on return and release the outgoing tail when its successor arrives."""
        playback = self._video
        # A completed movement clip owns its pixels and input map. Keep the
        # base reader parked so it cannot queue a seek or evict the next turn.
        if playback.buffered is None and hasattr(self._dcomp, "walk_for"):
            clip = self._dcomp.walk_for(action)
            if (clip is not None and clip.complete and clip.mask is pose.mask and clip.matches(pose)):
                return True
        target = playback.target
        if playback.video is not pose.video or not pose.first <= target < pose.first + pose.spec.frame_count:
            self._request_video(action, pose.index)
        elif playback.index != target and playback.has_ready(target):
            self._claim_video(action, target - pose.first, target, wide_window=0)
        return bool(self._idle_pose is pose and self._video is playback and playback.video is pose.video
                    and not playback.finished)

    def _has_idle_mask(self, pose: IdlePose) -> bool:
        if pose.mask is None or self._video is None:
            return False
        if pose.video is not self._video.video:
            clip = self._dcomp.walk_for(pose.frame.identity[1]) if hasattr(self._dcomp, "walk_for") else None
            return bool(clip is not None and clip.complete and clip.mask is pose.mask
                        and clip.matches(pose) and self._dcomp.can_play_idle(pose))
        if self._video.mask is pose.mask:
            return True
        atlas = getattr(self._dcomp, "_idle_atlas", None)
        if atlas is None or atlas.mask is not pose.mask:
            atlas = getattr(self._dcomp, "_saved_idle", None)
        if (atlas is None or atlas.mask is not pose.mask) and hasattr(self._dcomp, "walk_for"):
            atlas = self._dcomp.walk_for(pose.frame.identity[1])
        return bool(atlas is not None and atlas.mask is pose.mask and self._dcomp.can_play_idle(pose))

    def prepare_idle_strip(
        self, frame: RenderedFrame, image: QImage, clock: IdleClock, *, native: bool = False,
        preloader: AsyncAtlasPreloader | None = None,
    ) -> bool:
        """Return true only while a matching video loop covers this exact WebP strip."""
        self._idle_pose = None
        if (self._video is not None or self._closing or self._scale_preview or self._is_media_blocked()
                or not hasattr(self._dcomp, "can_play_idle") or frame.mirrored or frame.canonical_x_flipped
                or frame.image is not image or frame.body_image is not image or image.isNull()
                or image.format() != QImage.Format.Format_ARGB32_Premultiplied or len(frame.identity) != 5):
            return False
        _, action, _, index, _ = frame.identity
        definition = self._catalog.definition(action)
        spec = definition.spec
        if (definition.role is not ActionRole.IDLE or len(definition.layers) != 1
                or definition.layers[0].frame_map is not None or spec is None or spec.loops is not None
                or not 2 <= spec.frame_count <= 512
                or (self._video_decode_mode != "webp_only" and self._catalog.video_cell(action, index) is not None)):
            return False
        from ._dcomp_idle import IdlePose

        prime = None if native else self._prime_idle_strip
        if native and preloader is not None and spec.frame_count <= 32:
            prime = partial(self._prime_idle_strip, preloader=preloader)
        self._idle_pose = IdlePose(
            frame, None, None, 0, spec, image.size().toTuple(), clock,
            prime=prime, hit_image=image if native else None,
        )
        if native:
            return False
        if (hasattr(self._dcomp, "stage_idle_decoder")
                and self._dcomp.stage_idle_decoder(self._idle_pose)):
            self._idle_pose = None
            return True
        return False

    def _prime_idle_strip(
        self, pose: IdlePose, atlas: IdleAtlas, *, preloader: AsyncAtlasPreloader | None = None,
    ) -> StripPrimer | None:
        """Resolve keys on the GUI thread. Workers never read the window or catalog."""
        if self._strip_primer is not None and self._strip_primer.is_alive():
            atlas.prime_pending = True
            return None
        from ._idle_primer import StripPrimer

        _, action, quality = pose.frame.identity[:3]
        scale, dpr = self._scale_percent, max(1.0, self.devicePixelRatioF())
        cap = self._catalog.caps_strip_surface(action, scale, dpr, hardware=True)
        keys = []
        if preloader is not None:
            # Limit small native loops to spare space for the decoded image
            # and its presentation surface. Larger loops fill as they play.
            available = self._surface_cache.max_bytes - self._surface_cache.bytes_used
            needed = pose.size[0] * pose.size[1] * 8 * pose.spec.frame_count
            if (preloader.surface_cache is not self._surface_cache or self._use_window_mask
                    or pose.hit_image is None or pose.hit_image.size().toTuple() != pose.size
                    or needed > min(64 * 1024 * 1024, available)):
                return None
        for index in range(pose.spec.frame_count):
            if preloader is None:
                cell = self._catalog.strip_surface_key(action, index, quality)
                if cell is None:
                    return None
            else:
                cell = self._catalog.frame_request_key(action, index, quality)
                preloader.request_frame(
                    cell, partial(self._catalog.rendered_frame, action, index, quality), scale, dpr,
                    cap_to_native=cap, idle_lookahead=True,
                )
            keys.append((cell, scale, round(dpr * 1000), cap))
        if atlas.uses_scaled_cells:
            QTimer.singleShot(0, self, partial(
                # A slow first allocation or a busy decoder should not force
                # another full playback cycle to collect the missing cells.
                self._warm_scaled_strip, atlas, dict(enumerate(keys)), monotonic() + 2.,
            ))
            return None
        primer = StripPrimer(
            atlas, self._surface_cache, tuple(keys), self._dcomp.upload_bgra,
            max_wait=.25 if preloader is not None else None,
        )
        try:
            primer.start()
        except (OSError, RuntimeError):
            return None
        self._strip_primer = primer
        return primer

    def _warm_scaled_strip(self, atlas: IdleAtlas, remaining: dict[int, tuple], deadline: float) -> None:
        # DXGI stays on the window thread. Submit at most one unseen cell
        # per turn. Normal playback fills any misses after this short burst.
        display = self._dcomp
        if (self._closing or display is None or display._idle_atlas is not atlas
                or not atlas.surface or atlas.retired or atlas.complete or monotonic() >= deadline):
            return
        delay = 12
        try:
            for index, key in tuple(remaining.items()):
                if index in atlas.captured:
                    del remaining[index]
                    continue
                ready = self._surface_cache.cached_frame(key)
                if ready is None:
                    continue
                del remaining[index]
                frame, image, mask = ready
                if (mask is None and not frame.mirrored and not frame.canonical_x_flipped
                        and frame.image is image and frame.body_image is image):
                    atlas.capture_scaled(display, index, image)
                    # Windows can round a short positive timeout up to a
                    # whole timer interval. Yield to posted events between
                    # ready cells. Only sleep when we need the decoder.
                    delay = 0
                    break
        except Exception as error:
            _LOGGER.debug("Continuing with live scaled uploads: %s", error)
            return
        if remaining:
            QTimer.singleShot(delay, self, partial(self._warm_scaled_strip, atlas, remaining, deadline))

    def video_pose(
        self, action: ActionKey, index: int, quality: str, *, consume_opening: bool = False,
        wide_window: int = 0, idle_clock: IdleClock | None = None,
    ) -> RenderedFrame | None:
        """Skip WebP decoding only if this exact GPU pose has its own input mask."""
        self._idle_pose = None
        opening = self._video_opening_target
        if opening is not None and self._catalog.video_cell(action, index) != opening:
            return None
        self._video_pose_target = None
        if not consume_opening and self.has_buffered_video(action):
            if (pose := self.buffered_video_pose(action, index, quality)) is not None:
                return pose
        if opening is None and ((idle_clock is not None and not consume_opening)
                                or (index == 0 and getattr(self._dcomp, "_idle_atlas", None) is not None)):
            self._idle_pose = self._prepare_idle_pose(action, index, quality, idle_clock)
            if self._idle_pose is not None and self._dcomp.can_play_idle(self._idle_pose):
                if self._park_idle_reader(action, self._idle_pose):
                    return self._idle_pose.frame
                self._idle_pose = None
        if self._request_video(action, index, wide_window=wide_window) and self._video.mask is not None:
            # Only the opening receiver or prepare_video_opening consumes the reservation.
            if consume_opening:
                self._video_opening_target = None
            if self._idle_pose is not None:
                return self._idle_pose.frame
            return self._catalog.make_strip_rendered_frame(action, index, quality, QImage())
        self._idle_pose = None
        if (opening is None and self._video is not None and not self._video.finished
                and not self._video.mask_failed and self._video.video.hitmask_path is not None
                and self._video.index != self._video.target
                and self._catalog.video_cell(action, index) == (self._video.video, self._video.target)):
            # Until a new set_frame, the queued presentation still belongs to the old pose.
            self._video_pose_target = self._video.video, self._video.target
        return None

    def take_idle_fallback(self, action: ActionKey, index: int) -> int | None:
        """Return a late idle cell only for the currently displayed GPU clip."""
        playback = self._video
        if (playback is None or self._video_opening_target is not None
                or self._video_pose_target is not None or self._video_decode_mode != "auto"):
            return None
        missing = playback.take_idle_fallback(index)
        if (missing is None or not self.video_hw_active
                or self._catalog.video_cell(action, index) != (playback.video, playback.index)):
            return None
        return missing

    def video_caught_up(self, action: ActionKey, index: int) -> bool:
        """A single late sample is insufficient to retire a live WebP fallback."""
        playback = self._video
        return bool(
            playback is not None and playback.buffered is None and playback.frame is not None
            and playback.index == playback.target and self.video_hw_active
            and self._catalog.video_cell(action, index) == (playback.video, playback.index)
            and playback.has_ready(playback.index + 1) and playback.has_ready(playback.index + 2)
        )

    @property
    def video_pending(self) -> bool:
        playback = self._video
        if playback is None or playback.finished or playback.mask_failed or playback.index == playback.target:
            return False
        return (not playback.overdue
                and not DEFAULT_VIDEO_BREAKER.is_tripped(playback.video.codec, device=playback.device)
                and (playback.mask is not None or playback.video.hitmask_path is not None))

    @property
    def video_starting(self) -> bool:
        """The decoder is warming its first sample with a WebP pose on screen."""
        playback = self._video
        return bool(playback is not None and playback.index < 0 and not playback.finished
                    and not playback.mask_failed and playback.video.hitmask_path is not None
                    and not self.video_hw_active)

    def can_show_cached_idle(self, action: ActionKey, quality: str) -> bool:
        """Bridge an exact pending pose without interfering with a video handoff."""
        if self._video_opening_target is not None:
            return False
        if self.video_starting:
            return True
        frame, playback = self._current_frame, self._video
        if frame is None or playback is None:
            return False
        if playback.index < 0:
            # The outgoing wide pose still owns the visible hit mask while
            # the reader seeks to the first idle cell. Authorize only the
            # requested idle atlas, never a replay of the outgoing prefix.
            source = self._video_source(frame)
            idle = self._catalog.video_cell(action, 0)
            if (source is None or idle is None or idle[0] != playback.video
                    or self._video_pose_target != (playback.video, playback.target)
                    or self._catalog.definition(action).role is not ActionRole.IDLE
                    or frame.identity[2] != quality or not self._catalog.is_wide_action(frame.identity[1])):
                return False
            if playback.buffered is not None:
                return self._buffered_video(frame.identity[1], source) is not None
            # A late final sample can prevent the preemptive switch. We
            # need no retained texture to replace an already displayed pose
            # with its cached idle successor. Never reuse it for a GPU draw.
            hit = self._presented_video_hit
            return (
                hit is not None and hit[1] == source[1] and hit is self._video_hit
                and self._valid_video_output(playback, source[0])
                and self._dcomp_presented_key == self._dcomp_frame_key()
            )
        if (playback.mask is None
                or frame.identity[:3] != (self._catalog.pet_id, action, quality)):
            return False
        source = self._video_source(frame)
        return source is not None and source[0] == playback.video

    def is_decoding_pose(self, action: ActionKey, index: int) -> bool:
        """An exact request may still be decoding after the WebP fallback deadline."""
        target = self._video_pose_target
        return (target is not None and self._video_decode_mode == "auto"
                and target == self._catalog.video_cell(action, index))

    def is_video_pending_for(self, action: ActionKey, index: int) -> bool:
        """Return whether the exact (action, index) GPU video pose is actively decoding."""
        if not self.video_pending or self._video_decode_mode == "webp_only":
            return False
        source = self._catalog.video_cell(action, index)
        if source is None:
            return False
        playback = self._video
        return bool(
            playback is not None and playback.video == source[0] and playback.target == source[1]
        )

    def _wake_video_opening(self, opening: tuple[VideoAtlasDefinition, int]) -> None:
        # A synchronous callback may already have cancelled, claimed or replaced it.
        if self._video_opening_target is opening:
            self._video_opening_target = None
            if not self._closing:
                self.video_frame_available.emit()

    def _on_video_ready(self, playback: VideoPlayback) -> None:
        self._retiring_videos = [p for p in self._retiring_videos if not p.finished]
        if playback is self._retiring_video and playback.finished:
            self._retiring_video = None
            waiting, self._waiting_video = self._waiting_video, None
            if (waiting is not None and self._video is None and not self._closing and not self.presentation_active
                    and self._current_frame is not None and self._video_decode_mode == "auto"
                    and getattr(self._catalog, "has_video", False) and self.isVisible()
                    and not self._is_media_blocked()
                    and (source := self._video_source(self._current_frame)) and source[0] == waiting):
                atlas = self._retained_loop()
                if atlas is not None and atlas.video is waiting:
                    self._request_video(atlas.key[0][1], atlas.index_now())
                else:
                    self._present_current_frame()
            return
        if playback is self._click_video:
            action = self._click_sheet_action
            if (action is not None and self.body_click_pending and self._current_frame is not None
                    and not playback.finished and playback.mask is not None and playback.has_ready(playback.target)
                    and hasattr(self._dcomp, "prime_preview")):
                self._click_sheet_action = None
                try:
                    quality = self._current_frame.identity[2]
                    pose = self._prepare_idle_pose(action, 0, quality, None, preview=playback)
                    if pose is not None:
                        self._dcomp.prime_preview(pose)
                except Exception:
                    _LOGGER.debug("Click prefetch unavailable", exc_info=True)
            return
        if playback is not self._video or self._closing or not self.isVisible() or self._is_media_blocked():
            return
        if self.presentation_active:
            QTimer.singleShot(0, self, lambda p=playback: self._on_video_ready(p))
            return
        opening = self._video_opening_target
        pose = self._video_pose_target
        if playback.finished:
            if (opening is None and pose is None and self._current_frame is not None
                    and (current_source := self._video_source(self._current_frame)) is not None
                    and self._buffered_video(self._current_frame.identity[1], current_source) is not None):
                # A failed speculative idle read does not invalidate the
                # outgoing samples. Retire on the next non-buffered request.
                return
            # Device recreation discards the WebP swapchain too.
            redraw = playback.lost_device or self.video_hw_active or self._scaled_image.isNull()
            self._retire_failed_video(playback)
            if self._current_frame is not None and redraw:
                self._present_current_frame()
        elif DEFAULT_VIDEO_BREAKER.is_tripped(playback.video.codec, device=playback.device):
            self.release_video(keep_hit=True)
            if self._current_frame is not None:
                self._present_current_frame()
        elif playback.mask_failed and (opening or pose):
            # Failed or completed without delivering a mask/frame; notify pending video openings to fall back.
            self._video_pose_target = None
        elif (self._current_frame is not None
              and self._video_source(self._current_frame) == (playback.video, playback.target)):
            # A ready sample is not the phase currently visible on a moving loop.
            atlas = getattr(self._dcomp, "_idle_atlas", None)
            if (opening is None and pose is None and atlas is not None and atlas.active
                    and atlas.clock is not None and ((atlas.retired and atlas.decoder_until > monotonic())
                        or (atlas.video is playback.video and self._retained_loop() is atlas))):
                return
            # The opening WebP may already be displayed while MF warms up.
            if not self.video_hw_active or playback.index != playback.target:
                self._present_current_frame()
            if (playback is self._video and playback.index != playback.target
                    and not DEFAULT_VIDEO_BREAKER.is_tripped(playback.video.codec, device=playback.device)):
                return
        elif opening != (playback.video, playback.target) or not playback.has_ready(playback.target):
            # A queued notification may refer to an earlier cell. Keep the reservation on retry.
            if (opening or pose) and (self.video_pending or playback.has_ready(playback.target)):
                self.video_frame_available.emit()
            return

        if opening is not None:
            self._wake_video_opening(opening)
        elif pose is not None:
            self.video_frame_available.emit()

    def _video_source(self, frame: RenderedFrame) -> tuple[VideoAtlasDefinition, int] | None:
        identity = frame.identity
        if len(identity) == 5 and identity[0] == self._catalog.pet_id and type(identity[3]) is int:
            return self._catalog.video_cell(identity[1], identity[3])
        return None

    def _present_video(self, frame: RenderedFrame) -> bool:
        source = self._video_source(frame)
        buffered = self._buffered_video(frame.identity[1], source) if source is not None else None
        target = self._video_opening_target or self._video_pose_target
        if target is not None and buffered is None:
            if source != target:
                # A repaint must not undo a newer request, even within the same MP4.
                return False
            # Repainting the same cell does not start the waiting transaction.
            # Only its receiver or an explicit cancellation consumes the opening.
            self._video_pose_target = None
        if source is None:
            self.release_video()
            return False
        video, cell = source
        idle = self._idle_pose
        if (idle is not None and (idle.frame is not frame or buffered is not None
                or self._video is None or not self._has_idle_mask(idle)
                or idle.video is not video or not self._valid_video_output(self._video, video, cached=True)
                or self._video.finished or self._scale_preview
                or idle.size != surface_sizes(frame, self._scale_percent, self.devicePixelRatioF())[2:])):
            idle = None
        if idle is not None:
            try:
                if self._dcomp.play_idle(idle):
                    self._video_hit = idle.mask, cell
                    return True
            except Exception as error:
                if device_lost(error):
                    DEFAULT_VIDEO_BREAKER.record_device_failure(video.codec, self._video.device, str(error))
                    self.release_video(keep_hit=True)
                    self._recover_video_device()
                    return False
                raise
        if buffered is None and not self._request_video(frame.identity[1], frame.identity[3]):
            if self._video is not None:
                if DEFAULT_VIDEO_BREAKER.is_tripped(self._video.video.codec, device=self._video.device):
                    self.release_video(keep_hit=True)
            return False
        playback = self._video
        gpu = buffered.frames[cell] if buffered is not None else playback.frame
        mask = buffered.mask if buffered is not None else playback.mask
        try:
            if gpu.height % 2:
                raise ValueError("Invalid stacked alpha height")
            _, _, width, height = surface_sizes(frame, self._scale_percent, self.devicePixelRatioF())
            layer = self._catalog.definition(frame.identity[1]).layers[0]
            if not self._dcomp.present_video_frame(
                gpu.texture, gpu.subresource_index, content_w=gpu.width, content_h=gpu.height // 2,
                dst_w=width, dst_h=height, is_p010=gpu.is_p010, full_range=video.color_range == "full",
                mirror=frame.canonical_x_flipped, opacity=layer.opacity_percent / 100,
                **({"idle_pose": idle} if idle is not None else {}),
            ):
                raise RuntimeError("DirectComposition rejected the video frame")
            if mask is not None:
                self._video_hit = mask, cell
            return True
        except Exception as exc:
            lost = device_lost(exc) or getattr(self._dcomp, "video_device_lost", False)
            if lost:
                DEFAULT_VIDEO_BREAKER.record_device_failure(video.codec, playback.device, str(exc))
            elif isinstance(exc, ValueError):
                self._failed_video_assets.add(video)
            else:
                self._video_retry_after = monotonic() + 0.5
            self.release_video(keep_hit=True)
            if lost:
                self._recover_video_device()
            _LOGGER.warning("Video presentation failed, using WebP: %s", exc)
            return False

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
            self._sync_dcomp_click_through()
            if not self.hardware_accelerated:
                return False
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
        self._update_physical_offset()
        self._dcomp.sync_geometry(visible=True, force_zorder=True)
        self._sync_dcomp_click_through()
        if not self.hardware_accelerated:
            return False
        self._dcomp_hit_timer.start()
        return True

    def _teardown_dcomp(self, *, permanent: bool = False) -> bool:
        """Release the presenter and report whether its owner's cache was cleared."""
        self.release_video()
        self._dcomp_hit_timer.stop()
        presenter, self._dcomp = self._dcomp, None
        self._dcomp_hwnd = 0
        self._dcomp_phys_offset = QPoint()
        self._dcomp_presented_key = None
        if permanent:
            self._dcomp_failed = True
        cleared = False
        if presenter is not None:
            self._last_dcomp_hresult = getattr(presenter, "creation_hresult", None)
            if self._closing and callable(getattr(type(presenter), "retire", None)):
                from .async_preloader import collect_retired_images

                # A native close event can arrive before the host hides the pet.
                # Hand off the pixel references while the device is still here.
                images = None
                try:
                    images = collect_retired_images(self._clear_surface_cache)
                    cleared = True
                finally:
                    self._graphics_retirement = presenter.retire(images)
            else:
                presenter.close()
        if self.testAttribute(Qt.WidgetAttribute.WA_PaintOnScreen):
            self.setAttribute(Qt.WidgetAttribute.WA_PaintOnScreen, False)
        return cleared

    def _sync_dcomp_click_through(self, *, verify: bool = True) -> None:
        presenter = self._dcomp
        if presenter is None or not presenter.active or not self.isVisible():
            return
        try:
            if verify and hasattr(presenter, "ensure_hit_window"):
                presenter.ensure_hit_window()
            captured = self._drag_active or self._pending_press_offset is not None
            presenter.set_click_through(
                not captured and not self.body_hit_test(QPointF(self.mapFromGlobal(QCursor.pos())))
            )
        except Exception as error:
            _LOGGER.warning("DirectComposition hit-window recovery failed, using CPU QPainter: %s", error)
            self._teardown_dcomp(permanent=True)
            self._sync_raster_input()
            if self._current_frame is not None and self._scaled_image.isNull():
                self._request_fallback_surface(self._current_frame)
            else:
                self.update()

    def _poll_dcomp_state(self) -> None:
        # Another pet can trip this codec while this window holds a stationary pose.
        if (self._video is not None and self.isVisible() and not self.presentation_active
                and not self._is_media_blocked()):
            if DEFAULT_VIDEO_BREAKER.is_tripped(self._video.video.codec, device=self._video.device):
                self._on_video_ready(self._video)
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

    def _dcomp_frame_key(self, *, retained: bool = False) -> tuple[object, ...] | None:
        frame = self._current_frame
        if frame is None or (not retained and self._scaled_image.isNull() and not self.video_hw_active):
            return None
        return (
            frame.identity,
            self._scale_percent,
            round(max(1.0, float(self.devicePixelRatioF())) * 1000),
            frame.mirrored,
            self.width(),
            self.height(),
        )

    def _present_current_frame(self, *, dcomp_checked: bool = False) -> None:
        force_repaint = self._force_next_repaint
        self._force_next_repaint = False
        if not dcomp_checked and self.isVisible() and self._dcomp_eligible():
            self._ensure_dcomp()
        presenter = self._dcomp
        frame = self._current_frame
        key = self._dcomp_presented_key
        if (self._scale_preview and frame is not None and key is not None
                and key[0] == frame.identity and key[3] == frame.mirrored
                and key[2] == round(self.devicePixelRatioF() * 1000)
                and (self.video_hw_active if getattr(presenter, "video_active", False)
                     else not self._scaled_image.isNull())
                and self.isVisible() and self.hardware_accelerated
                and hasattr(presenter, "preview_scale") and presenter.preview_scale()):
            self._dcomp_presented_key = self._dcomp_frame_key()
            self._finish_frame_presentation()
            return
        previous_hit = self._video_hit
        self._video_hit = None
        strip = self._idle_pose
        if strip is not None:
            if (strip.video is not None or strip.frame is not frame or self._scale_preview
                    or self._closing or self._is_media_blocked()):
                strip = None
            elif strip.hit_image is not None:
                # Native sprites have a distinct hit-test resolution. The
                # compositor receives only the exact, already scaled surface.
                strip = replace(
                    strip, frame=replace(frame, image=self._scaled_image), size=self._scaled_image.size().toTuple(),
                    hit_image=None if self._actor_footprint else frame.body_image,
                )
            elif frame.image is not self._scaled_image:
                strip = None
        if frame is not None and strip is None and getattr(self._catalog, "has_video", False) and self.isVisible():
            presented = self._present_video(frame)
            if presented:
                self._fallback_serial = None
                self._presented_video_hit = self._video_hit
                if previous_hit != self._video_hit:
                    self._invalidate_video_input()
                    self._sync_dcomp_click_through(verify=False)
                self._dcomp_presented_key = self._dcomp_frame_key()
                self._finish_frame_presentation()
                return
            if self._scaled_image.isNull() and not self._is_media_blocked():
                key = self._dcomp_presented_key
                target = self._video_opening_target or self._video_pose_target
                if (target is not None and self.video_hw_active and self.video_pending
                        and self._video_source(frame) is not None
                        and target == (self._video.video, self._video.target)
                        and key is not None and key[2] == round(self.devicePixelRatioF() * 1000)
                        and key[-2:] == (self.width(), self.height())):
                    # Keep the last GPU surface during handoff. The outgoing pose was never drawn.
                    self._video_hit = self._presented_video_hit
                    if previous_hit != self._video_hit:
                        self._invalidate_video_input()
                    presenter.sync_geometry(visible=True)
                    return
                # Only use already-resident pixels here. A cache eviction must
                # never turn a GUI repaint into a disk, producer or budget wait.
                try:
                    with cached_atlas_reads():
                        restored, surface = self._scaled_surface(
                            frame, self._scale_percent, self.devicePixelRatioF(), cache_only=True,
                        )
                except AtlasCacheMiss:
                    if (key is not None and self.hardware_accelerated
                            and key[2] == round(self.devicePixelRatioF() * 1000)
                            and key[-2:] == (self.width(), self.height())):
                        self._video_hit = self._presented_video_hit
                        presenter.sync_geometry(visible=True)
                    if previous_hit != self._video_hit:
                        self._invalidate_video_input()
                        self._sync_dcomp_click_through(verify=False)
                    self._request_fallback_surface(frame)
                    return
                except PreloadCancelled:
                    # A retiring pack must not overwrite its successor's surface.
                    return
                if self._current_frame is not frame:
                    # The atlas error handler already displayed a safe idle pose.
                    return
                self._current_frame, self._scaled_image = restored, surface
                self._fallback_serial = None
            if previous_hit is not None:
                self._invalidate_video_input()
                self._sync_dcomp_click_through(verify=False)
        if (
            presenter is not None
            and presenter.active
            and self.isVisible()
            and self._current_frame is not None
            and not self._scaled_image.isNull()
        ):
            image, mirror = self._scaled_image, self._current_frame.mirrored
            if mirror and self._current_frame.canonical_x_flipped:
                # Present and a DComp transform commit can land on different refreshes.
                # Keep the shared source and its hit mask in canonical coordinates.
                image, mirror = presenter.mirrored_strip(image), False
            if presenter.present(image, mirrored=mirror, **({"idle_pose": strip} if strip is not None else {})):
                self._presented_video_hit = None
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
            self._transition_buffer.release()
            return False
        win_rect = wintypes.RECT()
        if not _get_window_rect(hwnd, ctypes.byref(win_rect)):
            self._transition_buffer.release()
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
            hwnd, phys_x, phys_y, phys_w, phys_h, self._scaled_image, mirrored=mirrored, dib_w=pre_w,
            buffer=self._transition_buffer,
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
            if hit is not None:
                self.click_preview_cancelled.emit()

    def cancel_pending_click(self) -> None:
        """Discard the delayed single-click action when another intent takes over."""
        self._single_click_timer.stop()
        if self._pending_body_hit is not None:
            self.click_preview_cancelled.emit()
        self._pending_body_hit = None
        self._pressed_body_hit = None
        if not self._drag_active:
            self._set_press_feedback(False)

    def _set_press_feedback(self, pressed: bool) -> None:
        if self._press_feedback == pressed:
            return
        self._press_feedback = pressed
        if pressed:
            self._previous_cursor = self.cursor() if self.testAttribute(Qt.WidgetAttribute.WA_SetCursor) else None
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif self._previous_cursor is None:
            self.unsetCursor()
        else:
            self.setCursor(self._previous_cursor)
            self._previous_cursor = None
        if not self.hardware_accelerated and self.isVisible() and not self._closing:
            self.update()

    def begin_close(self) -> None:
        """Retire pointer interactions and release any live scale preview."""
        self._closing = True
        self.release_video()
        self._transition_buffer.release()
        self._discard_frame_presentation()
        self.cancel_pending_click()
        self._clear_drag_state()
        self._scale_preview = False
        self._preview_base_image = None

    def release_render_buffers(self) -> None:
        """Release the hidden window's composited pixels without scheduling a paint."""
        self._exact_origin = None
        self._update_physical_offset()
        self._transition_buffer.release()
        self._discard_frame_presentation()
        self.cancel_pending_click()
        cleared = self._teardown_dcomp(permanent=False)
        self._scaled_image = QImage()
        self._scaled_mask = None
        self._preview_base_image = None
        if not cleared:
            self._clear_surface_cache()
        if self._current_frame is not None:
            self._current_frame = self._current_frame.body_only()

    def _clear_surface_cache(self) -> None:
        self._surface_cache.clear()

    def set_render_session(self, session: DecodeSession) -> None:
        previous = self._render_session
        if previous is not session:
            self.release_video(retire_idle=True)
            if self._fallback_running:
                self._surface_serial += 1
            self._fallback_serial = None
            self._failed_video_assets.clear()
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

    def _cap_to_native(self, frame: RenderedFrame, scale: int, dpr: float) -> bool:
        identity = frame.action_identity
        if (len(identity) > 1 and hasattr(self._catalog, "caps_strip_surface")
                and identity[0] == self._catalog.pet_id):
            return self._catalog.caps_strip_surface(identity[1], scale, dpr, hardware=self.hardware_accelerated)
        return self.hardware_accelerated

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
        _, _, width, height = surface_sizes(
            frame, scale_percent, screen_dpr, cap_to_native=self._cap_to_native(frame, scale_percent, screen_dpr)
        )
        if (base.width(), base.height()) != (width, height):
            scaled = base.scaled(
                width,
                height,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.FastTransformation,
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
        cache_only: bool = False,
    ) -> tuple[RenderedFrame, QImage]:
        gpu_only = frame.image.isNull() and frame.native_size is not None
        if preview and not gpu_only:
            return frame, self._scale_preview_surface(frame, scale_percent, screen_dpr)
        self._preview_base_image = None
        cap_to_native = self._cap_to_native(frame, scale_percent, screen_dpr)
        identity = frame.identity
        catalog = self._catalog
        action = identity[1] if len(identity) > 1 else None
        canonical = self._canonical_surface_key(frame)
        if (frame.native_size is None and frame.canonical_x_flipped and not frame.mirrored
                and len(identity) == 5 and identity[0] == catalog.pet_id and action in catalog.action_ids
                and isinstance(identity[3], int)):
            # Startup can supply a CPU-mirrored native pose alongside a warmed
            # unmirrored strip. Flip the physical pixels once, retaining native
            # geometry and the canonical cache entry for the opposite direction.
            cell = catalog.strip_surface_key(action, identity[3], identity[2])
            if cell is not None:
                warmed = self._surface_cache.get(cell, scale_percent, screen_dpr, cap_to_native=cap_to_native)
                if warmed is not None:
                    display = warmed.flipped(Qt.Orientation.Horizontal)
                    return replace(frame, image=display, body_image=display,
                                   native_size=(frame.image.width(), frame.image.height())), display
        cached = self._surface_cache.get(
            canonical or identity, scale_percent, screen_dpr, cap_to_native=cap_to_native
        )
        # A canonical cached strip already includes all the pixels needed for hit testing.
        if cached is not None and (canonical is not None or not gpu_only):
            if canonical is not None:
                frame = replace(frame, image=cached, body_image=cached)
            return frame, cached
        if gpu_only and cache_only:
            if cached is not None:
                ready = self._surface_cache.cached_frame(
                    (identity, scale_percent, round(screen_dpr * 1000), cap_to_native)
                )
                if ready is not None:
                    return ready[0], ready[1]
                # A non-canonical single-layer WebP already includes mirroring.
                return replace(frame, image=cached, body_image=cached, mirrored=False), cached
            if len(identity) != 5:
                raise AtlasCacheMiss
            native = catalog.cached_rendered_frame(action, identity[3], identity[2])
            if native is not None:
                return native, scale_surface(native, scale_percent, screen_dpr, cap_to_native=cap_to_native)
            if (self.isSignalConnected(QMetaMethod.fromSignal(self.fallback_frame_needed))
                    or not catalog.video_source_resident(action, identity[3])):
                raise AtlasCacheMiss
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
                        if gpu_only:
                            frame = source
                    else:
                        source = strip_source
                except AtlasFrameError as error:
                    if self.atlas_error_handler is None:
                        raise
                    self.atlas_error_handler(error)
                    if gpu_only:
                        return frame, QImage()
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
        scale, dpr = self._scale_percent, self.devicePixelRatioF()
        cap = self._cap_to_native(frame, scale, dpr)
        canonical = self._canonical_surface_key(frame)
        cached = self._surface_cache.get(canonical or frame.identity, scale, dpr, cap_to_native=cap)
        if cached is not None:
            if canonical is not None:
                frame = replace(frame, image=cached, body_image=cached)
            self.set_frame(frame, scale, prescaled=cached)
            return
        if self._is_media_blocked() or self._closing or not self.isVisible():
            return
        self._queue_surface(frame, serial, scale, dpr, cap, canonical, self._standalone_surface_ready)

    def _request_fallback_surface(self, frame: RenderedFrame) -> None:
        if self._closing or self._is_media_blocked() or self._fallback_serial == self._surface_serial:
            return
        self._fallback_serial = self._surface_serial
        if self.isSignalConnected(QMetaMethod.fromSignal(self.fallback_frame_needed)):
            self.fallback_frame_needed.emit(frame)
            return
        if not self._fallback_running:
            self._fallback_running = True
            scale, dpr = self._scale_percent, self.devicePixelRatioF()
            self._queue_surface(frame, self._surface_serial, scale, dpr, self._cap_to_native(frame, scale, dpr),
                                self._canonical_surface_key(frame), self._fallback_surface_ready)

    def _queue_surface(self, frame, serial, scale, dpr, cap, canonical, signal) -> None:
        catalog = self._catalog
        session = self._render_session
        mask_needed = self.uses_window_mask

        def render() -> None:
            result = error = None
            try:
                with session.processing() if session is not None else nullcontext():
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

    def _accept_fallback_surface(self, serial: int, result, error) -> None:
        self._fallback_running = False
        if (self._fallback_serial != self._surface_serial or self._closing or not self.isVisible()
                or self._is_media_blocked() or self._current_frame is None):
            return
        self._fallback_serial = None
        if serial != self._surface_serial:
            # Only one worker per window. Coalesce superseded poses to the latest.
            self._request_fallback_surface(self._current_frame)
            return
        if error is not None:
            if isinstance(error, AtlasFrameError) and self.atlas_error_handler is not None:
                self.atlas_error_handler(error)
            elif not isinstance(error, PreloadCancelled):
                _LOGGER.warning("Could not recover video pose: %s", error)
            return
        key, frame, surface, mask, scale, dpr, cap = result
        if (dpr != self.devicePixelRatioF() or cap != self._cap_to_native(frame, scale, dpr)
                or surface.isNull()):
            return
        self._surface_cache.put(key, scale, dpr, surface, cap_to_native=cap)
        # This is still the same pending presentation. Preserve its callback.
        self._current_frame, self._scaled_image, self._scaled_mask = frame, surface, mask
        self._present_current_frame()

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
        if dpr == self.devicePixelRatioF() and cap == self._cap_to_native(frame, scale, dpr):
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
        if self._idle_pose is not None and self._idle_pose.frame is not frame:
            self._idle_pose = None
        # A cached fallback may trail the clock by one or two cells. It must
        # not retarget a late decoder away from the exact requested cell.
        if (self._video is None or not self._video.overdue or self._video_pose_target is None
                or (source := self._video_source(frame)) is None
                or source[0] != self._video.video or source[1] == self._video.target):
            self._video_pose_target = None
        self._video_hit = None
        if self._video is not None:
            source = self._video_source(frame)
            if (self._idle_pose is not None and self._idle_pose.frame is frame
                    and source is not None and self._idle_pose.video is source[0]
                    and self._has_idle_mask(self._idle_pose)):
                self._video_hit = self._idle_pose.mask, source[1]
            elif self._video.mask is not None and source == (self._video.video, self._video.index):
                self._video_hit = self._video.mask, self._video.index
            elif source is not None and (saved := self._buffered_video(frame.identity[1], source)) is not None:
                self._video_hit = saved.mask, source[1]
        form_key = self.body_hit_context()[1] if self.body_hit_context is not None else self._last_form_key
        screen_dpr = max(1.0, float(self.devicePixelRatioF()))
        gpu_only_fast = (
            frame.image.isNull() and self._video_hit is not None
            and not preview and not self._scale_preview
            and previous is not None and self._scaled_image.isNull()
            and self._scale_percent == scale_percent and self._geometry_form == form_key
            and self._geometry_dpr == screen_dpr
            and self._frame_geometry().size() == self._geometry_size
            and (self._actor_footprint or not self._use_window_mask)
            and self._scaled_mask is None and prescaled_mask is None
            and previous.identity[:3] == frame.identity[:3] and previous.native_size == frame.native_size
            and previous.body_rect == frame.body_rect and previous.anchor == frame.anchor
            and previous.mirrored == frame.mirrored
            and previous.canonical_x_flipped == frame.canonical_x_flipped and previous.pixel_ratio == frame.pixel_ratio
        )
        if gpu_only_fast:
            self._current_frame = frame
            if self._tick_geometry is not None:
                self._tick_needs_present = True
            else:
                self._commit_presentation(self.geometry(), True)
            return
        if (prescaled is not None and not preview and not self._scale_preview
                and previous is not None and not prescaled.isNull() and not self._scaled_image.isNull()
                and self._scale_percent == scale_percent and self._geometry_form == form_key
                and self._geometry_dpr == screen_dpr == prescaled.devicePixelRatio() == self._scaled_image.devicePixelRatio()
                and prescaled.size() == self._scaled_image.size() and self._frame_geometry().size() == self._geometry_size
                and (self._actor_footprint or not self._use_window_mask)
                and self._scaled_mask is None and prescaled_mask is None
                and (frame.native_size is not None or previous.image.size() == frame.image.size())
                and previous.identity[:3] == frame.identity[:3] and previous.native_size == frame.native_size
                and previous.body_rect == frame.body_rect and previous.anchor == frame.anchor
                and previous.mirrored == frame.mirrored
                and previous.canonical_x_flipped == frame.canonical_x_flipped and previous.pixel_ratio == frame.pixel_ratio):
            self._current_frame = frame
            self._scaled_image = prescaled
            if self._tick_geometry is not None:
                self._tick_needs_present = True
            else:
                self._commit_presentation(self.geometry(), True)
            return
        anchor_global = self.global_anchor() if preserve_anchor else None

        self._scale_percent = scale_percent
        self._scale_preview = preview
        if preview and previous is not None and previous.identity != frame.identity:
            self._preview_base_image = frame.image
        if frame.image.isNull() and (self._video_hit is not None or (
                prescaled is None and getattr(self._catalog, "has_video", False)
                and self._video_source(frame) is not None)):
            self._preview_base_image = None
            self._scaled_image = QImage()
        elif prescaled is not None:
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
        previous_body = self._scaled_body_rect
        old_form, self._geometry_form = self._geometry_form, form_key
        self._geometry_dpr = screen_dpr
        self._geometry_size = QRect(0, 0, width, height).size()
        actor_rect = self._catalog.actor_rect(frame, form_key) if hasattr(self._catalog, "actor_rect") else None
        self._actor_footprint = actor_rect is not None
        if actor_rect is not None:
            factor = scale_percent / 100.0
            self._scaled_body_rect = QRectF(actor_rect.topLeft() * factor, actor_rect.size() * factor)
        else:
            self._scaled_body_rect = self._image_body_rect
        if (previous_body != self._scaled_body_rect or old_form != form_key or previous is None
                or previous.action_identity[:2] != frame.action_identity[:2]):
            self._anchor_dirty = True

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
        rect = QRect(origin.x(), origin.y(), width, height)
        if rect != self._frame_geometry():
            self._exact_origin = None
        if self._tick_geometry is not None:
            self._apply_geometry(rect)
            self._tick_needs_present = True
        else:
            self._commit_presentation(rect, True)

    def _frame_geometry(self) -> QRect:
        return self.geometry() if self._tick_geometry is None else self._tick_geometry

    def global_anchor(self) -> QPoint | None:
        if self._current_frame is None:
            return None
        return self._frame_geometry().topLeft() + self._scaled_anchor()

    def move_anchor(self, anchor: QPoint) -> None:
        rect = QRect(self._frame_geometry())
        rect.moveTopLeft(anchor - self._scaled_anchor())
        self._move_to(rect, None)

    def _move_to(self, rect: QRect, origin: QPointF | None) -> None:
        if self.presentation_active or not hasattr(self._dcomp, "set_physical_offset"):
            self._apply_geometry(rect)
            self._exact_origin = origin
        else:
            self._exact_origin = origin
            self._commit_presentation(rect, False)

    def snap_motion_origin(self) -> None:
        """End fractional movement at the hit window's integral position."""
        if self._exact_origin is not None:
            self._move_to(self._frame_geometry(), None)

    def _update_physical_offset(self) -> bool:
        if not self.hardware_accelerated or not hasattr(self._dcomp, "set_physical_offset"):
            self._dcomp_phys_offset = QPoint()
            return False
        exact = self._exact_origin
        if exact is None:
            self._dcomp_phys_offset = QPoint()
            return self._dcomp.set_physical_offset(0, 0)
        geom = self._frame_geometry()
        if abs(exact.x() - geom.x()) > 0.5 or abs(exact.y() - geom.y()) > 0.5:
            # The OS constrained the requested geometry or moved us to another display.
            self._exact_origin = None
            self._dcomp_phys_offset = QPoint()
            return self._dcomp.set_physical_offset(0, 0)
        screen = self.screen()
        base = screen.geometry().topLeft() if screen is not None else QPoint()
        dpr = float(self.devicePixelRatioF())

        # Both Qt conversions round half away from zero, including off-screen origins.
        visual = ((exact - QPointF(base)) * dpr).toPoint()
        native = (geom.topLeft() - base) * dpr
        offset = visual - native
        self._dcomp_phys_offset = offset
        return self._dcomp.set_physical_offset(offset.x(), offset.y())

    def visual_offset(self) -> QPointF:
        """Displacement of the visual relative to the integral Qt input window."""
        return QPointF(self._dcomp_phys_offset) / self.devicePixelRatioF()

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
        return self._presented_serial == self._surface_serial

    def after_frame_presented(self, callback: Callable[[], None]) -> None:
        """Run once after the current surface is drawn, unless it is discarded first."""
        self._after_frame = callback

    def _discard_frame_presentation(self) -> None:
        self._presented_serial = -1
        self._after_frame = None

    def _finish_frame_presentation(self) -> None:
        if self._closing or not self.isVisible() or self.isMinimized() or self.frame_pending:
            return
        self._presented_serial = self._surface_serial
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
        offset_changed = self._update_physical_offset()
        if needs_present:
            self._force_next_repaint = geometry_changed and size_changed
            try:
                self._present_current_frame()
            finally:
                self._force_next_repaint = False
        elif (geometry_changed or offset_changed) and self.hardware_accelerated and self.isVisible():
            self._dcomp.sync_geometry(visible=True)
        if self._anchor_dirty:
            self._anchor_dirty = False
            if not geometry_changed:
                self.body_anchor_changed.emit()
        if geometry_changed or offset_changed:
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
        if self.isVisible() and not self.hardware_accelerated and not self.frame_presented:
            self.repaint()

    def pet_position(self) -> QPointF:
        """Return the body's global top-left position."""
        return self.body_global_rect().topLeft()

    def move_pet(self, position: QPointF) -> None:
        """Move the window so the body, rather than the union frame, reaches *position*."""
        target = QPointF(position) - self._scaled_body_rect.topLeft()
        rect = QRect(self._frame_geometry())
        rect.moveTopLeft(QPoint(round(target.x()), round(target.y())))
        self._move_to(rect, target)

    def pet_size(self) -> QSizeF:
        """Return the scaled body size."""
        return self._scaled_body_rect.size()

    def body_global_rect(self) -> QRectF:
        """Return the scaled body bounds in global coordinates."""
        origin = QPointF(self._frame_geometry().topLeft()) + self.visual_offset()
        return self._scaled_body_rect.translated(origin)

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
        if not self._dcomp_phys_offset.isNull():
            local_position = QPointF(local_position) - self.visual_offset()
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
        if self._video_hit is not None:
            mask, index = self._video_hit
            atlas = getattr(self._dcomp, "_idle_atlas", None)
            if atlas is not None and atlas.active:
                index = atlas.hit_cell(mask, index)
            if not mask.hit_test(index, u, v, mirrored=frame.canonical_x_flipped):
                return None
            return int(u * frame.body_rect.width()), int(v * frame.body_rect.height())
        image = self._scaled_image if self._actor_footprint and frame.image is frame.body_image else frame.body_image
        if not (0 <= u < 1 and 0 <= v < 1) or image.isNull():
            return None
        width = image.width()
        x, y = int(u * width), int(v * image.height())
        atlas = getattr(self._dcomp, "_idle_atlas", None)
        if atlas is not None and atlas.active and (alpha := atlas.strip_mask(frame)) is not None:
            return (x, y) if alpha.pixelIndex(int(u * alpha.width()), int(v * alpha.height())) else None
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
        position = QPointF(position) - self.visual_offset()
        if self._actor_footprint:
            actor = self._scaled_body_rect
            nx = (position.x() - actor.left()) / actor.width()
            ny = (position.y() - actor.top()) / actor.height()
            if frame.canonical_x_flipped:
                nx = 1 - nx
        else:
            x, y = pixel
            size = frame.body_rect.size() if self._video_hit is not None else frame.body_image.size()
            if frame.canonical_x_flipped:
                x = size.width() - 1 - x
            nx = (x + 0.5) / size.width()
            ny = (y + 0.5) / size.height()
        return BodyHit(
            self.instance_id, generation, form_id, nx, ny,
            (position.x(), position.y()), zone_eligible=not transition,
        )

    def set_catalog(self, catalog: AnimationCatalog) -> None:
        """Replace the active catalog without recreating the window."""
        if self._enable_dcomp and self._video_decode_mode == "auto" and catalog.has_video:
            prewarm_hardware_capabilities(video=True)
        self.release_video(retire_idle=True)
        self._failed_video_assets.clear()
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
        self._geometry_size = None
        self._anchor_dirty = True
        self._actor_footprint = False
        self._preview_base_image = None
        self._form_head_ratios.clear()
        self._last_form_key = None
        self._dcomp_presented_key = None

    def raise_(self) -> None:
        super().raise_()
        if self._dcomp is not None and self._dcomp.active and self.isVisible():
            if self._dcomp._visible:
                self._dcomp.repair_zorder()
            else:
                self._dcomp.sync_geometry(visible=True, force_zorder=True)
        if self.isVisible():
            self.stacking_changed.emit(self.instance_id)

    def retime_loop(self, action: ActionKey, clock: IdleClock | None) -> bool:
        if clock is None or self._video_opening_target is not None or self._video_pose_target is not None:
            return False
        atlas = self._retained_loop(switching=True)
        if (atlas is None or atlas.key[0][1] != action
                or not self._dcomp.retime_loop(self._current_frame, clock, visible=self.isVisible())):
            return False
        if self._idle_pose is not None and self._idle_pose.frame is self._current_frame:
            self._idle_pose = replace(self._idle_pose, clock=clock)
        return True

    def _retained_loop(self, *, switching: bool = False) -> IdleAtlas | None:
        atlas = getattr(self._dcomp, "_idle_atlas", None)
        frame = self._current_frame
        if (atlas is None or frame is None or self._closing or self._scale_preview
                or self._is_media_blocked() or not atlas.active
                or (atlas.retired and not (switching and atlas.decoder_until > monotonic()))
                or not atlas.complete or atlas.clock is None or atlas.motion or atlas.spec.loops is not None
                or atlas.key[0] != frame.identity[:3] or atlas.key[1] != frame.canonical_x_flipped
                or self._dcomp_presented_key is None
                or self._dcomp_presented_key != self._dcomp_frame_key(retained=True)):
            return None
        return atlas

    def showEvent(self, event: QEvent) -> None:
        super().showEvent(event)
        if self._render_session is not None:
            self._render_session.set_visible(not self.isMinimized())
        if self._dcomp_eligible() and self._ensure_dcomp():
            if self._dcomp is not None:
                self._dcomp.sync_geometry(visible=True, force_zorder=True)
            atlas = self._retained_loop()
            if atlas is not None:
                # Reopen at the current phase, never at the last pre-hide sample.
                if self._video_decode_mode == "auto" and self._catalog.has_video:
                    self._request_video(atlas.key[0][1], atlas.index_now())
                if ((atlas.video is not None and self._video_decode_mode == "webp_only")
                        or (atlas.video is None and self._video is not None)):
                    self._dcomp.continue_until_redraw(self._current_frame)
                if atlas.active and self.hardware_accelerated:
                    self._finish_frame_presentation()
                else:
                    self._present_current_frame()
            elif self._current_frame is not None and (
                not self._scaled_image.isNull() or getattr(self._catalog, "has_video", False)
            ):
                self._present_current_frame(dcomp_checked=True)
        elif (self._current_frame is not None and self._scaled_image.isNull()
              and getattr(self._catalog, "has_video", False)):
            self._present_current_frame()
        elif self._actor_footprint:
            self._sync_raster_input()
        self.stacking_changed.emit(self.instance_id)
        self.visual_visibility_changed.emit(not self.isMinimized())

    def hideEvent(self, event: QEvent) -> None:
        self._exact_origin = None
        self._update_physical_offset()
        # hideEvent can run after isVisible() turns false. The hidden DComp
        # swapchain still owns the last committed pixels until teardown.
        self.release_video(keep_hit=self.hardware_accelerated and self._dcomp_presented_key is not None)
        self._transition_buffer.release()
        self._discard_frame_presentation()
        self._surface_serial += 1
        self._restore_raster_input()
        self.cancel_pending_click()
        self._cancel_pointer_capture()
        if self._render_session is not None:
            self._render_session.set_visible(False)
        self._dcomp_hit_timer.stop()
        if self._dcomp is not None and self._dcomp.active:
            if hasattr(self._dcomp, "cancel_idle_decoder"):
                self._dcomp.cancel_idle_decoder()
            if self._retained_loop() is not None:
                self._dcomp.hide(keep_loop=True)
            else:
                self._dcomp.hide()
        super().hideEvent(event)
        self.visual_visibility_changed.emit(False)
        self.input_geometry_changed.emit(self.instance_id)

    def moveEvent(self, event: QEvent) -> None:
        super().moveEvent(event)
        if self._suppress_resize_present and self.hardware_accelerated and hasattr(self._dcomp, "invalidate_geometry"):
            self._dcomp.invalidate_geometry()
        if not self._suppress_resize_present:
            self._exact_origin = None
            self._update_physical_offset()
            if self._dcomp_hwnd and self.hardware_accelerated and self.isVisible():
                probed = self._dcomp._pet_physical_rect() if hasattr(self._dcomp, "_pet_physical_rect") else None
                last_rect = getattr(self._dcomp, "_last_rect", None)
                if probed is not None and last_rect is not None and probed[2:] != last_rect[2:]:
                    self._dcomp.invalidate_geometry()
                else:
                    self._dcomp.sync_geometry(visible=True)
            self.input_geometry_changed.emit(self.instance_id)

    def resizeEvent(self, event: QEvent) -> None:
        super().resizeEvent(event)
        if not self._suppress_resize_present:
            self._exact_origin = None
            self._update_physical_offset()
        if self.hardware_accelerated and hasattr(self._dcomp, "invalidate_geometry"):
            self._dcomp.invalidate_geometry()
        if not self._suppress_resize_present and self.hardware_accelerated and self.isVisible():
            if self._current_frame is not None and (not self._scaled_image.isNull() or self._video is not None):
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
            if native.message == _WM_SETTINGCHANGE:
                self.environment_changed.emit()
            elif native.message in (_WM_LBUTTONDOWN, _WM_LBUTTONDBLCLK):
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
        elif event.type() == QEvent.Type.StyleChange and getattr(self, "_dcomp", None) is not None:
            self._sync_dcomp_click_through()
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
            self.snap_motion_origin()
            if self.hardware_accelerated and hasattr(self._dcomp, "invalidate_geometry"):
                self._dcomp.invalidate_geometry()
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
        if self._press_feedback:
            painter.setOpacity(0.9)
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
                self._set_press_feedback(True)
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
        offset = self._pending_press_offset
        press_position = self._pending_press_position
        if offset is not None and press_position is not None:
            if not event.buttons() & Qt.MouseButton.LeftButton:
                self._cancel_pointer_capture()
                super().mouseMoveEvent(event)
                return
            starting = not self._drag_active
            if starting:
                # The window itself can move under a stationary pointer.
                movement = event.globalPosition() - press_position
                threshold = QGuiApplication.styleHints().startDragDistance()
                if movement.manhattanLength() < threshold:
                    event.accept()
                    return
            # A drag can replace a wide action with a smaller idle pose. Submit
            # that pose at its final position, without a move at the old anchor.
            with self.presentation_tick() if starting and self.hardware_accelerated else nullcontext():
                if starting:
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
        self.input_geometry_changed.emit(self.instance_id)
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
                if self._pending_body_hit is hit:
                    self.click_preview_requested.emit(hit)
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
        if self._drag_active:
            self.snap_motion_origin()
        self._set_press_feedback(False)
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
