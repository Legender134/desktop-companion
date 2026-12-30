"""Lightweight, non-activating subtitles that follow the pet's visible body."""

from __future__ import annotations

from math import ceil
from typing import TYPE_CHECKING

from PySide6.QtCore import QEasingCurve, QEvent, QRect, QRectF, QTimer, QVariantAnimation, Qt
from PySide6.QtGui import (
    QColor, QFontMetricsF, QGuiApplication, QImage, QPainter, QPainterPath, QPen,
    QTextCursor, QTextDocument, QTextOption,
)
from PySide6.QtWidgets import QApplication, QWidget

from .ui.placement import work_area_for
from .ui.theme import make_theme, platform_hints, reduced_motion

if TYPE_CHECKING:
    from .pet_window import PetWindow
    from .voice_pack import VoicePackDefinition


_MAX_WIDTH = 360
_PADDING_X = 14
_PADDING_Y = 9
_TAIL_HEIGHT = 6
_GAP = 8
_RADIUS = 11
_FADE_MS = 180
_STREAM_LINES = 4
_STREAM_PREVIEW_CHARS = 512
_SUBTITLE_POINT_SIZE = 11.0


def prewarm_subtitle_font() -> None:
    """Resolve CJK fallback metrics and the first text layout on the GUI thread."""
    font = QApplication.font("QWidget")
    font.setPointSizeF(_SUBTITLE_POINT_SIZE)
    text = "桌面灵伴向你问好。江南的月色，今晚真美！"
    metrics = QFontMetricsF(font)
    document = QTextDocument()
    document.setDefaultFont(font)
    document.setDocumentMargin(0)
    document.setPlainText(text)
    document.setTextWidth(min(_MAX_WIDTH - 2 * _PADDING_X, ceil(metrics.horizontalAdvance(text)) + 1))
    document.size()


def prewarm_voice_subtitles(pack: VoicePackDefinition, dpr: float) -> None:
    """Prime Qt's GUI-thread glyph cache at the pet's actual display scale."""
    # Measuring a generic CJK sample leaves the first real subtitle paying
    # for unseen glyphs at paint time. Bound both the sample and the scratch
    # image. Actual captions are still laid out from their complete text.
    sample = "".join(dict.fromkeys("".join(clip.text for clip in pack.clips)))[:512]
    if not sample:
        return
    font = QApplication.font("QWidget")
    font.setPointSizeF(_SUBTITLE_POINT_SIZE)
    document = QTextDocument()
    document.setDefaultFont(font)
    document.setDocumentMargin(0)
    document.setPlainText(sample)
    document.setTextWidth(_MAX_WIDTH - 2 * _PADDING_X)
    ratio = max(1.0, min(dpr, 4.0))
    image = QImage(
        ceil(_MAX_WIDTH * ratio), ceil(min(document.size().height(), 512) * ratio),
        QImage.Format.Format_ARGB32_Premultiplied,
    )
    if image.isNull():
        return
    image.setDevicePixelRatio(ratio)
    image.fill(0)
    painter = QPainter(image)
    try:
        document.drawContents(painter)
    finally:
        painter.end()


class SpeechBubbleWindow(QWidget):
    """Paint plain text in its own top-level window, with a pet-relative anchor."""

    def __init__(self, pet_window: PetWindow, *, mode: str = "system") -> None:
        super().__init__(
            pet_window,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._pet = pet_window
        self._document = QTextDocument(self)
        self._document.setDocumentMargin(0)
        option = self._document.defaultTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        option.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self._document.setDefaultTextOption(option)
        self._text = ""
        self._needs_layout = False
        self._streaming = False
        self._stream_preview = False
        self._pending_stream_text: str | None = None
        self._stream_timer = QTimer(self)
        self._stream_timer.setSingleShot(True)
        self._stream_timer.setInterval(33)
        self._stream_timer.timeout.connect(self._flush_stream_text)
        self._preview_top = 0.0
        self._body = QRect()
        self._layout_limit = 0
        self._preferred_width = 0
        self._tail_x = 0
        self._screen_areas: list[QRect] | None = None
        self._needs_repaint = False
        self._opacity = 1.0
        self._fade = QVariantAnimation(self)
        self._fade.setDuration(_FADE_MS)
        self._fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade.valueChanged.connect(self._set_opacity)
        self._fade.finished.connect(self._clear)
        self._hold = QTimer(self)
        self._hold.setSingleShot(True)
        self._hold.timeout.connect(self.dismiss)
        self.set_theme(mode)

        app = QGuiApplication.instance()
        app.screenAdded.connect(self._connect_screen)
        app.screenRemoved.connect(self._on_screens_changed)
        for screen in app.screens():
            self._connect_screen(screen)
        hints = platform_hints()
        hints.colorSchemeChanged.connect(self._restyle)
        hints.accessibility().contrastPreferenceChanged.connect(self._restyle)
        self._pet.installEventFilter(self)
        if hasattr(self._pet, "body_anchor_changed"):
            self._pet.body_anchor_changed.connect(self.reanchor)

    def _connect_screen(self, screen) -> None:
        self._screen_areas = None
        screen.availableGeometryChanged.connect(self._on_screens_changed)
        screen.logicalDotsPerInchChanged.connect(self._refresh_font)
        self.reanchor()

    def _on_screens_changed(self, *_args: object) -> None:
        self._screen_areas = None
        self.reanchor()

    def set_theme(self, mode: str) -> None:
        self._theme_mode = mode
        self._restyle()

    def _restyle(self) -> None:
        theme = make_theme(self._theme_mode, "", "")
        self._surface = QColor(theme.panel)
        self._border = QColor(theme.line)
        self._text_color = QColor(theme.text)
        self._needs_repaint = True
        self.update()

    def show_text(self, text: str) -> None:
        self._hold.stop()
        self._stream_timer.stop()
        self._pending_stream_text = None
        self._streaming = self._stream_preview = False
        self._set_text(text)

    def begin_stream(self) -> None:
        self.dismiss()
        self._streaming = self._stream_preview = True

    def _flush_stream_text(self) -> None:
        pending = self._pending_stream_text
        self._pending_stream_text = None
        if pending is not None and pending != self._text:
            self._set_text(pending)

    def update_stream(self, text: str) -> None:
        """Show the latest cumulative assistant text in the desktop preview."""
        if not self._streaming:
            return
        preview = text[-_STREAM_PREVIEW_CHARS:]
        if preview == self._text and self._pending_stream_text is None:
            return
        if not self.isVisible():
            self._stream_timer.stop()
            self._pending_stream_text = None
            self._set_text(preview)
            return
        self._pending_stream_text = preview
        if not self._stream_timer.isActive():
            self._stream_timer.start()

    def end_stream(self, text: str | None = None, *, hold_ms: int | None = None) -> None:
        if not self._streaming:
            return
        self._stream_timer.stop()
        if text is not None:
            self._pending_stream_text = None
            preview = text[-_STREAM_PREVIEW_CHARS:]
            if preview != self._text:
                self._set_text(preview)
        else:
            self._flush_stream_text()
        self._streaming = False
        if hold_ms is not None and self._text:
            self._hold.start(max(0, hold_ms))

    def _set_text(self, text: str) -> None:
        self._fade.stop()
        self._opacity = 1.0
        first = not self._text
        self._text = text
        self._needs_repaint = True
        self._needs_layout = True
        if text:
            # Preserve synchronous time-to-first-token on a visible pet.
            # While hidden only the newest string survives until reanchor.
            if first or self.isVisible() or not self._stream_preview:
                self.reanchor()
        else:
            self.setAccessibleName("")
            self.hide()

    def dismiss(self, *, fade: bool = False) -> None:
        self._hold.stop()
        self._stream_timer.stop()
        self._pending_stream_text = None
        self._streaming = False
        if fade and self.isVisible() and self._text and not reduced_motion():
            self._fade.setStartValue(self._opacity)
            self._fade.setEndValue(0.0)
            self._fade.start()
        else:
            self._fade.stop()
            self._clear()

    def _set_opacity(self, opacity: float) -> None:
        self._opacity = opacity
        self.update()

    def _clear(self) -> None:
        self._text = ""
        self._needs_layout = False
        if not self._document.isEmpty():
            self._document.clear()
        self.setAccessibleName("")
        self.hide()

    def _refresh_font(self) -> None:
        if not self._text:
            return
        self._needs_layout = True
        self.reanchor()

    def _materialize_text(self) -> None:
        self._needs_layout = False
        self._document.setPlainText(self._text)
        font = self.font()
        font.setPointSizeF(_SUBTITLE_POINT_SIZE)
        self._document.setDefaultFont(font)
        metrics = QFontMetricsF(font, self)
        self._preferred_width = ceil(max(map(metrics.horizontalAdvance, self._text.splitlines() or [""])))
        self._layout_limit = 0
        self._needs_repaint = True

    def eventFilter(self, watched, event) -> bool:
        if watched is self._pet and self._text:
            match event.type():
                case QEvent.Type.Hide | QEvent.Type.Close:
                    self.hide()
                    self._stream_timer.stop()
                    self._flush_stream_text()
                case QEvent.Type.DevicePixelRatioChange:
                    self._refresh_font()
                case QEvent.Type.Move | QEvent.Type.Resize | QEvent.Type.Show | QEvent.Type.WindowStateChange:
                    self.reanchor()
        return False

    def _anchor_body_rect(self) -> QRect:
        getter = getattr(self._pet, "visible_body_global_rect", None)
        rect_f = getter() if callable(getter) else self._pet.body_global_rect()
        return QRectF(rect_f).toAlignedRect()

    def reanchor(self) -> None:
        if not self._text:
            return
        if not self._pet.isVisible() or self._pet.isMinimized():
            self.hide()
            return
        body = self._anchor_body_rect()
        if body.isEmpty():
            return
        was_visible = self.isVisible()
        if (
            was_visible
            and not self._needs_repaint
            and self._layout_limit != 0
            and self._screen_areas is not None
            and body == self._body
        ):
            return
        areas = self._screen_areas
        if areas is None:
            areas = [QRect(screen.availableGeometry()) for screen in QGuiApplication.screens()]
            self._screen_areas = areas
        if not any(not area.isEmpty() for area in areas):
            self.hide()
            return
        if self._needs_layout:
            self._materialize_text()
        self._body = body
        work = QRect(work_area_for(body, body.center(), areas))
        margin = min(6, (work.width() - 1) // 2, (work.height() - 1) // 2)
        work = work.adjusted(margin, margin, -margin, -margin)
        limit = min(_MAX_WIDTH, work.width())
        layout_changed = limit != self._layout_limit
        if layout_changed:
            self._layout_limit = limit
            content_width = max(1, min(self._preferred_width + 1, limit - 2 * _PADDING_X))
            self._document.setTextWidth(content_width)
            self._update_preview_top()
        width = min(work.width(), ceil(self._document.textWidth()) + 2 * _PADDING_X)
        content_height = ceil(self._document.size().height() - self._preview_top)
        height = min(work.height(), content_height + 2 * _PADDING_Y + _TAIL_HEIGHT)
        x = max(work.left(), min(body.center().x() - width // 2, work.right() - width + 1))
        y = max(work.top(), min(body.top() - _GAP - height, work.bottom() - height + 1))
        new_tail_x = body.center().x() - x
        tail_changed = new_tail_x != self._tail_x
        self._tail_x = new_tail_x
        target = QRect(x, y, width, height)
        prev_geometry = self.geometry()
        geometry_changed = prev_geometry != target
        size_changed = prev_geometry.size() != target.size()
        if geometry_changed:
            self.setGeometry(target)
        if not was_visible:
            self.show()
        if self._needs_repaint or layout_changed or tail_changed or size_changed or not was_visible:
            self._needs_repaint = False
            self.update()

    def _update_preview_top(self) -> None:
        self._preview_top = 0.0
        if not self._stream_preview:
            self.setAccessibleName(self._text)
            return
        # Layout is complete once size() has resolved the wrapping width.
        self._document.size()
        lines_remaining = _STREAM_LINES
        block = self._document.lastBlock()
        while block.isValid():
            layout = block.layout()
            line_count = layout.lineCount()
            if line_count >= lines_remaining:
                line = layout.lineAt(line_count - lines_remaining)
                self._preview_top = layout.position().y() + line.y()
                cursor = QTextCursor(self._document)
                cursor.setPosition(block.position() + line.textStart())
                cursor.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
                self.setAccessibleName(cursor.selectedText().replace("\u2029", "\n"))
                return
            lines_remaining -= line_count
            block = block.previous()
        self.setAccessibleName(self._text)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setOpacity(self._opacity)
        box_bottom = self.height() - _TAIL_HEIGHT - 1
        shape = QPainterPath()
        shape.addRoundedRect(QRectF(0.5, 0.5, self.width() - 1, box_bottom - 0.5), _RADIUS, _RADIUS)
        if self.width() > 2 * (_RADIUS + _TAIL_HEIGHT):
            tail_x = min(max(self._tail_x, _RADIUS + _TAIL_HEIGHT), self.width() - _RADIUS - _TAIL_HEIGHT)
            tail = QPainterPath()
            tail.moveTo(tail_x - _TAIL_HEIGHT, box_bottom - 1)
            tail.lineTo(tail_x, self.height() - 0.5)
            tail.lineTo(tail_x + _TAIL_HEIGHT, box_bottom - 1)
            tail.closeSubpath()
            shape = shape.united(tail)
        painter.setBrush(self._surface)
        painter.setPen(QPen(self._border, 1))
        painter.drawPath(shape)
        painter.translate(_PADDING_X, _PADDING_Y)
        painter.setClipRect(QRectF(0, 0, self._document.textWidth(), max(0, box_bottom - 2 * _PADDING_Y + 1)))
        painter.translate(0, -self._preview_top)
        context = self._document.documentLayout().PaintContext()
        context.palette.setColor(context.palette.ColorRole.Text, self._text_color)
        self._document.documentLayout().draw(painter, context)
