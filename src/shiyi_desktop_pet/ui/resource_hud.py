"""Draggable floating real-time resource HUD (CPU, RAM, GPU VRAM, frame cache)."""

from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QGridLayout, QWidget

from ..resource_monitor import (
    ProcessResourceSampler,
    ResourceSnapshot,
    format_backend_label,
    format_memory_bytes,
)
from .placement import work_area_for
from .theme import stylesheet
from .widgets import GlassPanel, SpiritPillButton, column, label, row, rule


class ResourceHudWindow(GlassPanel):
    """Compact always-on-top glass HUD displaying live CPU/RAM/VRAM telemetry."""

    dismissed = Signal()

    def __init__(self, manager, state):
        super().__init__(
            None,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.manager = manager
        self.state = state
        self._sampler = ProcessResourceSampler()
        self._drag_press_global: QPoint | None = None
        self._drag_origin: QPoint | None = None
        self._dragging = False
        self._placed = False
        self.setObjectName("resourceHud")
        self.setWindowTitle("实时资源监控")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setCursor(Qt.CursorShape.OpenHandCursor)

        outer = column(self, self.shadow_margin + 10, 6)
        header = row(gap=6)
        self.title_label = label("实时资源占用", "heading")
        self.title_label.setStyleSheet("font-size: 13px;")
        header.addWidget(self.title_label)
        self.backend_badge = label("GPU", "tag")
        self.backend_badge.setObjectName("resourceHudBackend")
        header.addWidget(self.backend_badge)
        header.addStretch()
        self.close_button = SpiritPillButton(
            "×", self.close, name="resourceHudClose", role="quiet",
            hint="关闭悬浮资源监控", theme=state.theme(),
        )
        self.close_button.setFixedSize(22, 22)
        self.close_button.setCursor(Qt.CursorShape.ArrowCursor)
        header.addWidget(self.close_button)
        outer.addLayout(header)
        outer.addWidget(rule())

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(4)
        self.cpu_value = self._metric_cell(grid, 0, 0, "CPU 占用", "resourceHudCpu")
        self.vram_value = self._metric_cell(grid, 0, 1, "独显显存", "resourceHudVram")
        self.ram_value = self._metric_cell(grid, 1, 0, "进程内存", "resourceHudRam")
        self.cache_value = self._metric_cell(grid, 1, 1, "帧缓存", "resourceHudCache")
        outer.addLayout(grid)

        self.footer_label = label("", "caption")
        self.footer_label.setObjectName("resourceHudFooter")
        outer.addWidget(self.footer_label)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self.sample_now)

        self.apply_theme()
        self.sample_now()

    @staticmethod
    def _metric_cell(grid: QGridLayout, row_idx: int, col_idx: int, caption: str, name: str):
        cell = QWidget()
        layout = column(cell, 0, 1)
        layout.addWidget(label(caption, "caption"))
        val = label("—", "heading")
        val.setObjectName(name)
        val.setStyleSheet("font-size: 14px;")
        layout.addWidget(val)
        grid.addWidget(cell, row_idx, col_idx)
        return val

    def apply_theme(self) -> None:
        theme = self.state.theme()
        if theme != getattr(self, "theme", None):
            self.set_theme(theme)
            self.close_button.set_theme(theme)
            self.setStyleSheet(
                stylesheet(theme)
                + """
                QPushButton[role="quiet"] { padding: 0px; font-size: 13px; }
                """
            )

    def sample_now(self) -> ResourceSnapshot:
        snap = self._sampler.sample(self.state.app)
        self.cpu_value.setText(f"{snap.cpu_percent:.1f}%")
        self.vram_value.setText(format_memory_bytes(snap.vram_dedicated_bytes))
        self.ram_value.setText(format_memory_bytes(snap.ram_working_set_bytes))
        cache_used = format_memory_bytes(snap.surface_cache_bytes)
        cache_max = format_memory_bytes(snap.surface_cache_budget_bytes) if snap.surface_cache_budget_bytes else "—"
        self.cache_value.setText(f"{cache_used} / {cache_max}")
        backend = format_backend_label(snap, compact=True)
        self.backend_badge.setText(f"{backend} · 视频硬解" if snap.video_hw_active else backend)
        self.backend_badge.setToolTip(snap.hw_summary)
        shared = format_memory_bytes(snap.vram_shared_bytes)
        priv = format_memory_bytes(snap.ram_private_bytes)
        self.footer_label.setText(
            f"共享显存 {shared} · 私有内存 {priv} · 活跃灵伴 {snap.pet_count} 只（按住可拖动）"
        )
        if not self._placed:
            self.adjustSize()
            self._place_default()
        else:
            hint = self.sizeHint().expandedTo(QSize(284, 128))
            if self.width() < hint.width() or self.height() < hint.height():
                self.resize(self.size().expandedTo(hint))
                self.move(self._clamp_pos(self.pos(), self.geometry().center()))
        return snap

    def _place_default(self) -> None:
        areas = [s.availableGeometry() for s in QApplication.screens()]
        if not areas:
            return
        screen = areas[0]
        margin = 16
        size = self.sizeHint().expandedTo(QSize(268, 128))
        self.resize(size)
        x = max(screen.left() + margin, screen.right() - size.width() - margin)
        y = max(screen.top() + margin, screen.top() + margin)
        self.move(x, y)
        self._placed = True

    def _clamp_pos(self, pos: QPoint, cursor: QPoint) -> QPoint:
        areas = [s.availableGeometry() for s in QApplication.screens()]
        if not areas:
            return pos
        area = work_area_for(QRect(pos, self.size()), cursor, areas)
        margin = 6
        x = max(area.left() + margin, min(pos.x(), area.right() - self.width() - margin + 1))
        y = max(area.top() + margin, min(pos.y(), area.bottom() - self.height() - margin + 1))
        return QPoint(x, y)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.apply_theme()
        self.sample_now()
        if not self._timer.isActive():
            self._timer.start()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        self._clear_drag()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._timer.stop()
        self._clear_drag()
        self._sampler.close()
        self.dismissed.emit()
        super().closeEvent(event)

    def _clear_drag(self) -> None:
        self._drag_press_global = None
        self._drag_origin = None
        if self._dragging:
            self._dragging = False
            self.setCursor(Qt.CursorShape.OpenHandCursor)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_press_global = event.globalPosition().toPoint()
            self._drag_origin = self.pos()
            self._dragging = False
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_press_global is not None and self._drag_origin is not None:
            if not (event.buttons() & Qt.MouseButton.LeftButton):
                self._clear_drag()
                return
            cursor_global = event.globalPosition().toPoint()
            delta = cursor_global - self._drag_press_global
            if not self._dragging and delta.manhattanLength() >= QApplication.startDragDistance():
                self._dragging = True
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
            if self._dragging:
                self._placed = True
                self.move(self._clamp_pos(self._drag_origin + delta, cursor_global))
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._drag_press_global is not None:
            self._clear_drag()
            event.accept()
            return
        super().mouseReleaseEvent(event)
