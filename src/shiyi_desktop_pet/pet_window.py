"""Transparent, alpha-shaped widget used to render and interact with the pet."""

from __future__ import annotations

from contextlib import contextmanager

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSizeF, QTimer, Qt, Signal
from PySide6.QtGui import (
    QBitmap,
    QGuiApplication,
    QImage,
    QMouseEvent,
    QPaintEvent,
    QPainter,
)
from PySide6.QtWidgets import QWidget

from .animation_catalog import AnimationCatalog
from .async_preloader import SurfaceCache, scale_surface, surface_sizes, window_mask_image
from .models import ActionId, RenderedFrame


class PetWindow(QWidget):
    """Render frames and publish user intent without making behavior decisions."""

    action_requested = Signal(object)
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
    ) -> None:
        super().__init__(parent)
        self._catalog = catalog
        self._use_window_mask = bool(use_window_mask)
        self._current_frame: RenderedFrame | None = None
        self._tick_geometry: QRect | None = None
        self._scaled_image = QImage()
        self._scaled_body_rect = QRectF()
        self._scale_percent = 100
        self._scale_preview = False
        self._surface_cache = SurfaceCache()
        self._pending_press_offset: QPointF | None = None
        self._pending_press_position: QPointF | None = None
        self._drag_active = False
        self._dispatching_single_click = False
        self._single_click_timer = QTimer(self)
        self._single_click_timer.setSingleShot(True)
        self._single_click_timer.timeout.connect(self._confirm_single_click)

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
    def dispatching_single_click(self) -> bool:
        """True while delivering the confirmed left click's random action."""
        return self._dispatching_single_click

    def _confirm_single_click(self) -> None:
        self._dispatching_single_click = True
        try:
            self.action_requested.emit(ActionId.RANDOM)
        finally:
            self._dispatching_single_click = False

    def release_render_buffers(self) -> None:
        """Release the hidden window's composited pixels without scheduling a paint."""
        self._single_click_timer.stop()
        self._scaled_image = QImage()
        self._clear_surface_cache()
        if self._current_frame is not None:
            self._current_frame = self._current_frame.body_only()

    def _clear_surface_cache(self) -> None:
        self._surface_cache.clear()

    def _scaled_surface(
        self,
        frame: RenderedFrame,
        scale_percent: int,
        screen_dpr: float,
        *,
        preview: bool = False,
    ) -> QImage:
        cached = self._surface_cache.get(frame.identity, scale_percent, screen_dpr)
        if cached is not None:
            return cached
        scaled = scale_surface(frame, scale_percent, screen_dpr)
        if not preview:
            action = frame.identity[1] if len(frame.identity) > 1 else None
            resident = (action in self._catalog.action_ids
                        and self._catalog.prefers_resident_surfaces(action, scale_percent, screen_dpr))
            self._surface_cache.put(frame.identity, scale_percent, screen_dpr, scaled, resident=resident)
        return scaled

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

        self._current_frame = frame
        self._scale_percent = scale_percent
        self._scale_preview = preview
        source_dpr = max(1.0, float(frame.pixel_ratio))
        logical_scale = (scale_percent / 100.0) / source_dpr
        screen_dpr = max(1.0, float(self.devicePixelRatioF()))
        width, height, _, _ = surface_sizes(frame, scale_percent, screen_dpr)
        self._scaled_image = prescaled if prescaled is not None else self._scaled_surface(
            frame, scale_percent, screen_dpr, preview=preview
        )
        self._scaled_body_rect = QRectF(
            frame.body_rect.x() * logical_scale,
            frame.body_rect.y() * logical_scale,
            frame.body_rect.width() * logical_scale,
            frame.body_rect.height() * logical_scale,
        )

        if self._use_window_mask:
            mask = prescaled_mask if prescaled_mask is not None else window_mask_image(
                frame, self._scaled_image, scale_percent, screen_dpr
            )
            self.setMask(QBitmap.fromImage(mask))
        elif not self.mask().isEmpty():
            self.clearMask()

        origin = anchor_global - self._scaled_anchor() if anchor_global is not None else self._frame_geometry().topLeft()
        self._apply_geometry(QRect(origin.x(), origin.y(), width, height))
        self.update()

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
        try:
            yield
        finally:
            rect, self._tick_geometry = self._tick_geometry, None
            self._apply_geometry(rect)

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

    def body_hit_test(self, local_position: QPointF) -> bool:
        """Return whether *local_position* touches an opaque body pixel."""
        frame = self._current_frame
        if frame is None or not self._scaled_body_rect.contains(local_position):
            return False
        scale = (self._scale_percent / 100.0) / max(1.0, float(frame.pixel_ratio))
        source_x = int((local_position.x() - self._scaled_body_rect.x()) / scale)
        source_y = int((local_position.y() - self._scaled_body_rect.y()) / scale)
        if not (
            0 <= source_x < frame.body_image.width()
            and 0 <= source_y < frame.body_image.height()
        ):
            return False
        return frame.body_image.pixelColor(source_x, source_y).alpha() > 0

    def set_catalog(self, catalog: AnimationCatalog) -> None:
        """Replace the active catalog without recreating the window."""
        self._catalog = catalog
        self._clear_surface_cache()

    def event(self, event: QEvent) -> bool:
        result = super().event(event)
        if event.type() == QEvent.Type.DevicePixelRatioChange and self._current_frame is not None:
            self.set_frame(self._current_frame, self._scale_percent, preview=self._scale_preview)
        return result

    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        if self._current_frame is None:
            return
        painter = QPainter(self)
        surface_size = self._scaled_image.deviceIndependentSize()
        if abs(surface_size.width() - self.width()) < 1 and abs(surface_size.height() - self.height()) < 1:
            painter.drawImage(QPoint(0, 0), self._scaled_image)
        else:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawImage(QRectF(self.rect()), self._scaled_image)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.body_hit_test(event.position())
        ):
            self._single_click_timer.stop()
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
            event.accept()
            return
        if (
            event.button() == Qt.MouseButton.MiddleButton
            and self.body_hit_test(event.position())
        ):
            self._single_click_timer.stop()
            self.action_requested.emit(ActionId.RANDOM)
            event.accept()
            return
        if (
            event.button() == Qt.MouseButton.RightButton
            and self.body_hit_test(event.position())
        ):
            self._single_click_timer.stop()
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
                self._single_click_timer.stop()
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
