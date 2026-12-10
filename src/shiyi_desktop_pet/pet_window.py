"""Transparent, alpha-shaped widget used to render and interact with the pet."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
import logging
import sys

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSizeF, QTimer, Qt, Signal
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
from .models import ActionId, RenderedFrame

_LOGGER = logging.getLogger(__name__)


class PetWindow(QWidget):
    """Render frames and publish user intent without making behavior decisions."""

    action_requested = Signal(object)
    body_pressed = Signal()
    menu_requested = Signal(QPoint)
    drag_started = Signal()
    drag_moved = Signal(QPoint)
    drag_finished = Signal(QPoint)

    def __init__(
        self,
        catalog: AnimationCatalog,
        parent: QWidget | None = None,
        *,
        use_window_mask: bool = True,
        enable_dcomp: bool = False,
    ) -> None:
        super().__init__(parent)
        self._catalog = catalog
        self._use_window_mask = bool(use_window_mask)
        self._enable_dcomp = bool(enable_dcomp)
        self._dcomp: DCompPresenter | None = None
        self._dcomp_hwnd: int = 0
        self._dcomp_failed = False
        self._dcomp_presented_key: tuple[object, ...] | None = None
        self._current_frame: RenderedFrame | None = None
        self._tick_geometry: QRect | None = None
        self._tick_needs_present = False
        self._suppress_resize_present = False
        self._scaled_image = QImage()
        self._preview_base_image: QImage | None = None
        self._scaled_body_rect = QRectF()
        self._form_head_ratios: dict[tuple[str, object], tuple[float, float]] = {}
        self._last_form_key: str | None = None
        self._scale_percent = 100
        self._scale_preview = False
        self._surface_cache = SurfaceCache()
        self._pending_press_offset: QPointF | None = None
        self._pending_press_position: QPointF | None = None
        self._drag_active = False
        self._dispatching_single_click = False
        self.media_blocked_supplier: Callable[[], bool] | None = None
        self.atlas_error_handler: Callable[[AtlasFrameError], None] | None = None

        self._single_click_timer = QTimer(self)
        self._single_click_timer.setSingleShot(True)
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

    @property
    def current_frame(self) -> RenderedFrame | None:
        return self._current_frame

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
    def dispatching_single_click(self) -> bool:
        """True while delivering the confirmed left click's random action."""
        return self._dispatching_single_click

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
            presenter = DCompPresenter(hwnd)
        except Exception as error:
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
                return
            self._teardown_dcomp(permanent=True)
        self.update()

    def _confirm_single_click(self) -> None:
        self._dispatching_single_click = True
        try:
            self.action_requested.emit(ActionId.RANDOM)
        finally:
            self._dispatching_single_click = False

    def cancel_pending_click(self) -> None:
        """Discard the delayed single-click action when another intent takes over."""
        self._single_click_timer.stop()

    def release_render_buffers(self) -> None:
        """Release the hidden window's composited pixels without scheduling a paint."""
        self.cancel_pending_click()
        self._teardown_dcomp(permanent=False)
        self._scaled_image = QImage()
        self._preview_base_image = None
        self._clear_surface_cache()
        if self._current_frame is not None:
            self._current_frame = self._current_frame.body_only()

    def _clear_surface_cache(self) -> None:
        self._surface_cache.clear()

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
        canonical = None
        if (
            frame.native_size is not None
            and len(identity) == 5
            and identity[0] == catalog.pet_id
            and action in catalog.action_ids
            and isinstance(identity[2], str)
            and isinstance(identity[3], int)
            and frame.mirrored == (catalog.definition(action).mirror_of is not None)
        ):
            canonical = catalog.strip_surface_key(action, identity[3], identity[2])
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
        if source.mirrored != frame.mirrored:
            # Composed fallback may already have mirrored the pixels on the CPU.
            canonical = None
            frame = replace(
                frame, image=scaled, body_image=source.body_image, body_rect=source.body_rect,
                anchor=source.anchor, mirrored=source.mirrored,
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
            unmirrored = replace(frame, mirrored=False) if canonical is not None else None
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
        self._scaled_body_rect = QRectF(
            frame.body_rect.x() * logical_scale,
            frame.body_rect.y() * logical_scale,
            frame.body_rect.width() * logical_scale,
            frame.body_rect.height() * logical_scale,
        )

        if self._use_window_mask:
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
            self._suppress_resize_present = True
            try:
                self._apply_geometry(QRect(origin.x(), origin.y(), width, height))
            finally:
                self._suppress_resize_present = False
            self._present_current_frame()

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

    def _commit_presentation(self, rect: QRect, needs_present: bool) -> None:
        geometry_changed = rect != self.geometry()
        self._suppress_resize_present = True
        try:
            self._apply_geometry(rect)
        finally:
            self._suppress_resize_present = False
        if needs_present:
            self._present_current_frame()
        elif geometry_changed and self.hardware_accelerated and self.isVisible():
            self._dcomp.sync_geometry(visible=True)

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
        if self.isVisible() and not self.hardware_accelerated:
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
        identity = getattr(frame, "identity", ())
        action = identity[1] if len(identity) > 1 else None
        form_key = self._last_form_key
        if action is not None and hasattr(catalog, "action_ids") and action in catalog.action_ids:
            resolved_form = catalog.form_for_action(action, form_key)
            if resolved_form is not None:
                form_key = resolved_form
                self._last_form_key = resolved_form
        if form_key is not None and hasattr(catalog, "idle_action_for"):
            try:
                idle_action = catalog.idle_action_for(form_key)
            except KeyError:
                idle_action = catalog.idle_action()
        else:
            idle_action = catalog.idle_action() if hasattr(catalog, "idle_action") else ActionId.IDLE
        cache_key = (getattr(catalog, "pet_id", ""), idle_action)
        cached = self._form_head_ratios.get(cache_key)
        if cached is not None:
            return cached
        sample: QImage | None = None
        if action == idle_action and not frame.body_image.isNull():
            sample = frame.body_image
        elif hasattr(catalog, "rendered_frame") and hasattr(catalog, "action_ids") and idle_action in catalog.action_ids:
            try:
                idle_frame = catalog.rendered_frame(idle_action, 0)
                if not idle_frame.body_image.isNull():
                    sample = idle_frame.body_image
            except AtlasFrameError:
                sample = None
        if sample is None or sample.isNull():
            sample = frame.body_image if not frame.body_image.isNull() else self._scaled_image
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
        frame = self._current_frame
        if frame is None or not self._scaled_body_rect.contains(local_position):
            return False
        body_w = self._scaled_body_rect.width()
        body_h = self._scaled_body_rect.height()
        if body_w <= 0 or body_h <= 0:
            return False
        img_w = frame.body_image.width()
        img_h = frame.body_image.height()
        source_x = int((local_position.x() - self._scaled_body_rect.x()) * img_w / body_w)
        source_y = int((local_position.y() - self._scaled_body_rect.y()) * img_h / body_h)
        if not (0 <= source_x < img_w and 0 <= source_y < img_h):
            return False
        if getattr(frame, "mirrored", False):
            source_x = img_w - 1 - source_x
        return frame.body_image.pixelColor(source_x, source_y).alpha() > 0

    def set_catalog(self, catalog: AnimationCatalog) -> None:
        """Replace the active catalog without recreating the window."""
        self._catalog = catalog
        self._preview_base_image = None
        self._form_head_ratios.clear()
        self._last_form_key = None
        self._clear_surface_cache()

    def raise_(self) -> None:
        super().raise_()
        if self._dcomp is not None and self._dcomp.active and self.isVisible():
            self._dcomp.sync_geometry(visible=True, force_zorder=True)

    def showEvent(self, event: QEvent) -> None:
        super().showEvent(event)
        if self._dcomp_eligible() and self._ensure_dcomp():
            if self._dcomp is not None:
                self._dcomp.sync_geometry(visible=True, force_zorder=True)
            if self._current_frame is not None and not self._scaled_image.isNull():
                self._present_current_frame()

    def hideEvent(self, event: QEvent) -> None:
        self._dcomp_hit_timer.stop()
        if self._dcomp is not None and self._dcomp.active:
            self._dcomp.hide()
        super().hideEvent(event)

    def moveEvent(self, event: QEvent) -> None:
        super().moveEvent(event)
        if (
            not self._suppress_resize_present
            and self._dcomp is not None
            and self._dcomp.active
            and self.isVisible()
        ):
            self._dcomp.sync_geometry(visible=True)

    def resizeEvent(self, event: QEvent) -> None:
        super().resizeEvent(event)
        if not self._suppress_resize_present and self.hardware_accelerated and self.isVisible():
            if self._current_frame is not None and not self._scaled_image.isNull():
                self._present_current_frame()
            else:
                self._dcomp.sync_geometry(visible=True)

    def closeEvent(self, event: QEvent) -> None:
        self._teardown_dcomp(permanent=False)
        super().closeEvent(event)

    def event(self, event: QEvent) -> bool:
        result = super().event(event)
        if event.type() == QEvent.Type.DevicePixelRatioChange and self._current_frame is not None:
            try:
                self.set_frame(
                    self._current_frame, self._scale_percent, preview=self._scale_preview
                )
            except AtlasFrameError as error:
                if self.atlas_error_handler is not None:
                    self.atlas_error_handler(error)
                else:
                    _LOGGER.warning("Ignoring atlas error during DevicePixelRatioChange: %s", error)
        return result

    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        if self._current_frame is None:
            return
        if self.hardware_accelerated:
            key = self._dcomp_frame_key()
            if key is not None and key != self._dcomp_presented_key:
                self._present_current_frame()
            return
        painter = QPainter(self)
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

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.body_hit_test(event.position())
        ):
            self.cancel_pending_click()
            self._clear_drag_state()
            self.action_requested.emit(ActionId.JUMP)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.body_hit_test(event.position())
        ):
            self._pending_press_position = QPointF(event.position())
            self._pending_press_offset = (
                event.position() - self._scaled_body_rect.topLeft()
            )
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
        if (
            event.button() == Qt.MouseButton.RightButton
            and self.body_hit_test(event.position())
        ):
            self.cancel_pending_click()
            self.body_pressed.emit()
            self.menu_requested.emit(event.globalPosition().toPoint())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        offset = self._pending_press_offset
        press_position = self._pending_press_position
        if offset is not None and press_position is not None:
            if not self._drag_active:
                movement = event.position() - press_position
                threshold = QGuiApplication.styleHints().startDragDistance()
                if movement.manhattanLength() < threshold:
                    event.accept()
                    return
                self._drag_active = True
                self.cancel_pending_click()
                self.drag_started.emit()
            target = (event.globalPosition() - offset).toPoint()
            self.drag_moved.emit(target)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        offset = self._pending_press_offset
        if event.button() == Qt.MouseButton.LeftButton and offset is not None:
            was_dragging = self._drag_active
            target = (event.globalPosition() - offset).toPoint() if was_dragging else None
            self._clear_drag_state()
            if target is not None:
                self.drag_finished.emit(target)
            else:
                self._single_click_timer.start(
                    QGuiApplication.styleHints().mouseDoubleClickInterval()
                )
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _clear_drag_state(self) -> None:
        self._pending_press_offset = None
        self._pending_press_position = None
        self._drag_active = False

    def _scaled_anchor(self) -> QPoint:
        assert self._current_frame is not None
        scale = (self._scale_percent / 100.0) / max(1.0, float(self._current_frame.pixel_ratio))
        return QPoint(
            round(self._current_frame.anchor.x() * scale),
            round(self._current_frame.anchor.y() * scale),
        )
