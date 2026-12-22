"""Shared Qt controls for the compact panel and the companion library."""

from html import escape
from math import ceil
from time import monotonic
import weakref

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSignalBlocker, QSize, Qt, Signal, QTimer, QVariantAnimation
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractButton, QButtonGroup, QFrame, QHBoxLayout, QLabel, QLayout, QPushButton, QSizePolicy,
    QScrollArea, QSlider, QSpinBox, QStyle, QStyleOptionButton, QVBoxLayout, QWidget,
)

from ..storage_service import StorageUsageCache, format_storage_size, format_usage_total
from .icons import glyph, icon
from .theme import Theme, blend, make_theme, reduced_motion


CENTER = Qt.AlignmentFlag.AlignCenter
LEFT = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter


def label(text, role="", *, wrap=False):
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    item.setProperty("role", role)
    item.setWordWrap(wrap)
    return item


def set_label_role(item: QWidget, role: str) -> None:
    """Update a widget's dynamic `role` stylesheet property cleanly."""
    if item.property("role") == role:
        return
    item.setProperty("role", role)
    item.style().unpolish(item)
    item.style().polish(item)
    item.update()


class ConfirmArmStore(QObject):
    """Persist two-step confirmation state across page rebuilds on an owner window."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._entries: dict[str, tuple[float, QTimer, weakref.ReferenceType | None, str, str]] = {}

    def is_armed(self, key: str) -> bool:
        entry = self._entries.get(key)
        if entry is None:
            return False
        deadline = entry[0]
        if monotonic() >= deadline:
            self.disarm(key)
            return False
        return True

    def disarm(self, key: str) -> None:
        entry = self._entries.pop(key, None)
        if entry is None:
            return
        _, timer, ref, normal_text, normal_a11y = entry
        timer.stop()
        timer.deleteLater()
        btn = ref() if ref is not None else None
        if btn is not None:
            self._apply_visual(btn, False, normal_text, normal_a11y, "")

    def has_armed(self) -> bool:
        return any(self.is_armed(key) for key in tuple(self._entries))

    def disarm_all(self, *, except_key: str | None = None) -> None:
        for key in tuple(self._entries):
            if key != except_key:
                self.disarm(key)

    @staticmethod
    def _apply_visual(btn: QAbstractButton, armed: bool, normal_text: str, normal_a11y: str, confirm_text: str) -> None:
        try:
            btn.setText(confirm_text if armed else normal_text)
            btn.setAccessibleName(f"{normal_a11y}（{confirm_text}）" if armed else normal_a11y)
            btn.setProperty("armed", armed)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
            btn.update()
        except RuntimeError:
            pass

    def bind(
        self,
        button: QAbstractButton,
        key: str,
        callback,
        *,
        confirm_text: str = "确认删除？",
        timeout_ms: int = 3000,
    ) -> None:
        normal_text = button.text()
        normal_a11y = button.accessibleName() or normal_text
        if self.is_armed(key):
            deadline, timer, _, _, _ = self._entries[key]
            self._entries[key] = (deadline, timer, weakref.ref(button), normal_text, normal_a11y)
            self._apply_visual(button, True, normal_text, normal_a11y, confirm_text)

        def on_click(_checked=False):
            if self.is_armed(key):
                self.disarm(key)
                callback()
                return
            self.disarm_all(except_key=key)
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda k=key: self.disarm(k))
            deadline = monotonic() + timeout_ms / 1000.0
            self._entries[key] = (deadline, timer, weakref.ref(button), normal_text, normal_a11y)
            self._apply_visual(button, True, normal_text, normal_a11y, confirm_text)
            timer.start(timeout_ms)

        button.clicked.connect(on_click)


def _plain_tooltip(text):
    # Qt auto-detects rich text in tooltips, including remote names and track titles.
    if "<" in text:
        return "<qt>" + escape(text).replace("\n", "<br>") + "</qt>"
    return text


class ElidedLabel(QLabel):
    """Keep a label on one line and retain its full text for accessibility."""

    def __init__(self, text, role):
        super().__init__(text)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setProperty("role", role)
        self.setToolTip(_plain_tooltip(text))

    def setText(self, text):
        super().setText(text)
        self.setToolTip(_plain_tooltip(text))

    def minimumSizeHint(self):
        return QSize(0, self.sizeHint().height())

    def paintEvent(self, event):
        QFrame.paintEvent(self, event)
        painter = QPainter(self)
        area = self.contentsRect()
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, area.width())
        self.style().drawItemText(painter, area, LEFT, self.palette(), self.isEnabled(),
                                  text, self.foregroundRole())


def column(parent=None, margin=0, gap=6):
    layout = QVBoxLayout(parent)
    layout.setContentsMargins(margin, margin, margin, margin)
    layout.setSpacing(gap)
    return layout


def row(parent=None, gap=6):
    layout = QHBoxLayout(parent)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(gap)
    return layout


def rule():
    line = QFrame()
    line.setProperty("role", "rule")
    line.setFixedHeight(1)
    return line


def surface():
    item = QFrame()
    item.setProperty("role", "surface")
    return item


class StorageBar(QFrame):
    """Compact managed usage summary and storage-directory shortcut."""

    def __init__(self, usage_cache: StorageUsageCache, change_directory, *, theme: Theme):
        super().__init__()
        self._usage_cache = usage_cache
        self.setObjectName("storageBar")
        self.setProperty("role", "surface")

        details = column(gap=3)
        self.path = ElidedLabel("", "caption")
        self.path.setObjectName("storageBarPath")
        self.summary = label("", "caption", wrap=True)
        self.summary.setObjectName("storageBarSummary")
        details.addWidget(self.path)
        details.addWidget(self.summary)
        self.change_button = SpiritPillButton(
            "更改目录", change_directory, name="storageBarChangeDirectory", symbol="folder", theme=theme,
        )
        self.change_button.setAccessibleName("更改目录")
        layout = row(self, 10)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.addLayout(details, 1)
        layout.addWidget(self.change_button)
        self._usage_cache.changed.connect(self._sync_measurement)
        self._sync_measurement()
        self._usage_cache.request()

    def set_migrating(self, migrating: bool) -> None:
        self.change_button.setEnabled(not migrating)

    def _sync_measurement(self) -> None:
        path = f"当前目录：{self._usage_cache.root}"
        self.path.setText(path)
        self.path.setToolTip(path)
        self.path.setAccessibleName(path)
        measurement = self._usage_cache.measurement
        if measurement is None:
            self.summary.setText("正在统计资源占用和磁盘剩余空间…")
            return
        used = (format_usage_total(measurement.usage, self._usage_cache.last_complete_usage)
                if measurement.usage is not None else "无法读取")
        free = (format_storage_size(measurement.free_bytes)
                if measurement.free_bytes is not None else "无法读取")
        self.summary.setText(f"受管资源占用 {used} · 所在卷剩余 {free}")


def fitted_image(painter, image, box):
    if image is None or image.isNull():
        return
    size = image.size().scaled(box.size().toSize(), Qt.AspectRatioMode.KeepAspectRatio)
    target = QRectF(0, 0, size.width(), size.height())
    target.moveCenter(box.center())
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    painter.drawImage(target, image)


def draw_portrait(painter, box, preview, name, theme):
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(theme.tint))
    painter.drawRoundedRect(box, box.width() * .28, box.width() * .28)
    if preview:
        fitted_image(painter, preview.avatar, box.adjusted(2, 2, -2, -2))
    else:
        painter.setPen(QColor(theme.accent))
        painter.drawText(box, CENTER, name[:1])


class Portrait(QWidget):
    def __init__(self, preview, name, theme, side):
        super().__init__()
        self.preview, self.name, self.theme = preview, name, theme
        self.setFixedSize(side, side)
        self.setAccessibleName(name)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        draw_portrait(p, QRectF(self.rect()), self.preview, self.name, self.theme)


class FigurePlate(QWidget):
    """An uncropped specimen portrait above a fine engraved baseline."""

    def __init__(self, preview, name, theme):
        super().__init__()
        self.preview, self.name, self.theme = preview, name, theme
        self.setMinimumSize(124, 165)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAccessibleName(f"{name}全身立绘")

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self.theme
        box = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(blend(t.canvas, t.raw_accent, .08)))
        p.drawRoundedRect(box, 8, 8)
        middle = box.center()
        radius = min(box.width() * .37, box.height() * .38)
        ring = QRectF(middle.x()-radius, middle.y()-radius, 2*radius, 2*radius)
        p.setBrush(QColor(blend(t.canvas, t.raw_accent, .14)))
        p.setPen(QPen(QColor(blend(t.canvas, t.raw_accent, .31)), 1))
        p.drawEllipse(ring)
        p.setBrush(Qt.BrushStyle.NoBrush)
        outer = ring.adjusted(-6, -6, 6, 6)
        for start in (15, 195):
            p.drawArc(outer, start*16, 82*16)
        floor = box.bottom() - 9
        p.drawLine(QPointF(box.width()*.23, floor), QPointF(box.width()*.77, floor))
        if self.preview:
            fitted_image(p, self.preview.figure, box.adjusted(10, 8, -10, -9))
        else:
            p.setPen(QColor(t.text))
            p.drawText(box, CENTER, self.name)


class GlassPanel(QWidget):
    shadow_margin = 8

    def set_theme(self, theme):
        self.theme = theme
        self._shadow_key = None
        self.update()

    def paintEvent(self, event):
        dpr = self.devicePixelRatioF()
        key = (self.size(), dpr, self.theme)
        if getattr(self, "_shadow_key", None) != key:
            self._shadow_key = key
            self._back = QPixmap(ceil(self.width()*dpr), ceil(self.height()*dpr))
            self._back.setDevicePixelRatio(dpr)
            self._back.fill(Qt.GlobalColor.transparent)
            p = QPainter(self._back)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            m = self.shadow_margin + .5
            rect = QRectF(self.rect()).adjusted(m, m, -m, -m)
            p.setBrush(Qt.BrushStyle.NoBrush)
            if not self.theme.high_contrast:
                for spread in range(7, 0, -1):
                    p.setPen(QPen(QColor(4, 14, 15, 4 + (8-spread)*3), 1.8))
                    p.drawRoundedRect(rect.adjusted(-spread, -spread, spread, spread),
                                      14+spread, 14+spread)
            p.setBrush(QColor(self.theme.panel))
            p.setPen(QPen(QColor(self.theme.line), 1))
            p.drawRoundedRect(rect, 14, 14)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(blend(self.theme.panel, self.theme.text, .09)), 1))
            p.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 13, 13)
            p.end()
        QPainter(self).drawPixmap(0, 0, self._back)


def draw_action_note(painter, area, theme, *, muted, sound_enabled, hovered=False):
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    if hovered:
        painter.setBrush(QColor(theme.tint))
        hover = QRectF(0, 0, 22, 22)
        hover.moveCenter(area.center())
        painter.drawRoundedRect(hover, 5, 5)
    painter.setOpacity(.65 if muted else 1.0 if sound_enabled else .38)
    image = glyph("note_muted" if muted else "note_on", theme.muted if muted or not sound_enabled else theme.accent,
                  14, painter.device().devicePixelRatioF())
    painter.drawPixmap(area.center() - QPointF(7, 7), image)
    if not muted and not sound_enabled:
        painter.setOpacity(1)
        painter.setBrush(QColor(theme.warning))
        painter.drawEllipse(area.center() + QPointF(6, 6), 1.5, 1.5)
    painter.restore()


class SpiritPillButton(QPushButton):
    hinted = Signal(str, str)

    def setToolTip(self, text):
        super().setToolTip(_plain_tooltip(text))

    def __init__(self, text, callback=None, *, name="", role="", hint="", detail="",
                 checked=None, symbol="", theme=None, badge="", audio=False, elide=False,
                 audio_callback=None):
        super().__init__(text)
        self.badge = badge
        self.audio = audio
        self.theme = None
        self._symbol = symbol
        self._icon_role = role
        self._audio_callback = audio_callback if audio else None
        self._audio_muted = False
        self._sound_enabled = True
        self._audio_pressed = False
        self._audio_hovered = False
        self._pointer_inside = False
        if self._audio_callback is not None:
            self.setMouseTracking(True)
        if theme is None and (self._audio_callback is not None or self._symbol):
            theme = make_theme("system", "", "default")
        self.elide = elide
        if elide:
            self.setSizePolicy(QSizePolicy.Policy.Preferred, self.sizePolicy().verticalPolicy())
        self.hint, self.detail = hint or text, detail
        self.setAccessibleName(text or hint or name)
        self.setAccessibleDescription(detail or self.hint)
        self.setProperty("role", role)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        if name:
            self.setObjectName(name)
        if checked is not None:
            self.setCheckable(True)
            self.setChecked(checked)
        if self._symbol:
            self.setIconSize(QSize(16, 16))
        self.set_theme(theme)
        if callback:
            self.clicked.connect(lambda _=False: callback())

    def set_theme(self, theme):
        if theme == self.theme:
            return
        self.theme = theme
        if self._symbol and theme is not None:
            color = theme.on_accent if self._icon_role == "primary" else theme.accent
            self.setIcon(icon(self._symbol, color))
        self.update()

    def event(self, event):
        if hasattr(self, "hint"):
            if event.type() == QEvent.Type.Enter:
                position = event.position().toPoint() if hasattr(event, "position") else QPoint(-1, -1)
                self._pointer_inside = True
                self._audio_hovered = self._audio_hit_rect().contains(position)
                self._emit_hint()
            elif event.type() == QEvent.Type.FocusIn:
                self._emit_hint()
            elif event.type() == QEvent.Type.Leave:
                self._pointer_inside = False
                if self._audio_hovered:
                    self._audio_hovered = False
                    self.update()
        return super().event(event)

    def _audio_hit_rect(self):
        if self._audio_callback is None:
            return QRect()
        return QRect(max(0, self.width() - 28), 0, min(28, self.width()), self.height())

    def _audio_hint(self):
        if self._audio_muted:
            return f"{self.text()} · 已单独静音（点击恢复音效）"
        if self._sound_enabled:
            return f"{self.text()} · 专属音效已开启（点击单独静音）"
        return "全局声音已关（点顶栏恢复）· 本动作预设为开启"

    def _emit_hint(self):
        if self._audio_hovered:
            self.hinted.emit(self._audio_hint(), self.detail)
        else:
            self.hinted.emit(self.hint, self.detail)

    def set_audio_state(self, *, muted, sound_enabled):
        if (muted, sound_enabled) == (self._audio_muted, self._sound_enabled):
            return
        self._audio_muted, self._sound_enabled = muted, sound_enabled
        self.update()
        if self._audio_hovered:
            self._emit_hint()

    def hitButton(self, point):
        return super().hitButton(point) and not self._audio_hit_rect().contains(point)

    def _update_audio_hover(self, position):
        hovered = self._audio_hit_rect().contains(position)
        changed = hovered != self._audio_hovered
        entered = not self._pointer_inside
        self._pointer_inside = True
        self._audio_hovered = hovered
        if entered or changed:
            self._emit_hint()
        if changed:
            self.update()

    def mouseMoveEvent(self, event):
        self._update_audio_hover(event.position().toPoint())
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event):
        self._update_audio_hover(event.position().toPoint())
        if event.button() == Qt.MouseButton.LeftButton and self._audio_hovered:
            self._audio_pressed = True
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self._audio_callback is not None:
            self.mousePressEvent(event)
        else:
            super().mouseDoubleClickEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._audio_pressed:
            self._audio_pressed = False
            event.accept()
            if self._audio_hit_rect().contains(event.position().toPoint()):
                self._audio_callback()
            return
        super().mouseReleaseEvent(event)

    def sizeHint(self):
        size = super().sizeHint()
        if self.badge:
            size.setWidth(size.width() + self.fontMetrics().horizontalAdvance(self.badge) + 9)
        if self.audio:
            size.setWidth(size.width() + (28 if self._audio_callback is not None else 13))
        return size

    def minimumSizeHint(self):
        size = super().minimumSizeHint()
        if self.elide:
            size.setWidth(0)
        return size

    def nextCheckState(self):
        # The accepted application command determines the new selection.
        pass

    def paintEvent(self, event):
        if not self.badge and not self.audio:
            if not self.elide:
                return super().paintEvent(event)
            option = QStyleOptionButton()
            self.initStyleOption(option)
            area = self.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, option, self)
            width = area.width() - (option.iconSize.width() + 4 if not option.icon.isNull() else 0)
            option.text = self.fontMetrics().elidedText(option.text, Qt.TextElideMode.ElideRight, width)
            painter = QPainter(self)
            self.style().drawControl(QStyle.ControlElement.CE_PushButton, option, painter, self)
            return
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = ""
        p = QPainter(self)
        self.style().drawControl(QStyle.ControlElement.CE_PushButton, option, p, self)
        area = self.rect().adjusted(8, 0, -7, 0)
        color = self.palette().buttonText().color()
        hit = self._audio_hit_rect()
        if not hit.isEmpty():
            p.setPen(QColor(self.theme.line))
            p.drawLine(hit.left(), 5, hit.left(), self.height() - 6)
            draw_action_note(p, QRectF(hit), self.theme, muted=self._audio_muted,
                             sound_enabled=self._sound_enabled, hovered=self._audio_hovered)
            area.setRight(hit.left() - 5)
        p.setPen(color)
        font = QFont(self.font())
        font.setPixelSize(12)
        p.setFont(font)
        badge_width = p.fontMetrics().horizontalAdvance(self.badge)
        p.drawText(area, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self.badge)
        if self.audio and hit.isEmpty():
            note = glyph("sound", color.name(), 13, self.devicePixelRatioF())
            p.drawPixmap(area.right() - badge_width - 13, area.center().y() - 6, note)
            badge_width += 14
        p.setFont(self.font())
        area.adjust(0, 0, -badge_width - 4, 0)
        p.drawText(area, LEFT, p.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, area.width()))


class PetChoiceButton(SpiritPillButton):
    def __init__(self, pet, preview, theme, selected, callback, *, compact=False, status=""):
        super().__init__("", callback, name=f"pet_{pet.pet_id}", checked=selected,
                         hint=f"切换到{pet.display_name}" if compact else f"浏览{pet.display_name}的小传")
        self.preview, self.theme = preview, theme
        self.display_name, self.status, self.compact = pet.display_name, status, compact
        self.setAccessibleName(f"{pet.display_name} {status}".strip())
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)
        line_h = self.fontMetrics().height()
        self.setFixedHeight(max(49, 25 + line_h + 7) if compact else max(100, 52 + line_h * 2 + 16))

    def sizeHint(self):
        return QSize(56 if self.compact else 112, self.height())

    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        side = 25 if self.compact else 52
        box = QRectF((self.width()-side)/2, 3 if self.compact else 8, side, side)
        draw_portrait(p, box, self.preview, self.display_name, self.theme)
        p.setPen(QColor(self.theme.accent if self.isChecked() else self.theme.text))
        line_h = max(18, p.fontMetrics().height() + 2)
        name_box = QRectF(3, box.bottom() + (2 if self.compact else 4), self.width()-6, line_h)
        p.drawText(name_box, CENTER, p.fontMetrics().elidedText(self.display_name, Qt.TextElideMode.ElideRight, int(name_box.width())))
        if self.status:
            font = QFont(self.font())
            font.setPixelSize(12)
            p.setFont(font)
            p.setPen(QColor(self.theme.muted))
            p.drawText(name_box.translated(0, line_h - 1), CENTER,
                       p.fontMetrics().elidedText(self.status, Qt.TextElideMode.ElideRight, int(name_box.width())))


class ToggleSwitch(QAbstractButton):
    def __init__(self, name, checked, theme, callback):
        super().__init__()
        self.theme = theme
        self.setAccessibleName(name)
        self.setCheckable(True)
        self.setChecked(checked)
        self.setFixedSize(46, 28)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.clicked.connect(lambda _=False: callback())

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self.theme
        checked = self.isChecked()
        enabled = self.isEnabled()
        if enabled:
            track = t.accent_fill if checked else blend(t.elevated, t.line, .65 if t.dark else .42)
            border = t.accent_fill if checked else t.line
            knob = t.on_accent_fill if checked else (t.text if t.dark else t.panel)
        elif checked:
            track = blend(t.panel, t.accent_fill, .35)
            border = blend(t.panel, t.accent_fill, .48)
            knob = blend(t.panel, t.text, .55)
        else:
            track = t.canvas
            border = blend(t.canvas, t.line, .55)
            knob = t.disabled_text
        if self.hasFocus() and enabled:
            p.setPen(QPen(QColor(t.text), 1.8))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(QRectF(1.5, 2.5, 43, 23), 11.5, 11.5)
        p.setPen(QPen(QColor(border), 1))
        p.setBrush(QColor(track))
        p.drawRoundedRect(QRectF(3.5, 4, 39, 20), 10, 10)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(knob))
        p.drawEllipse(QRectF(24.5 if checked else 6.5, 7, 14, 14))


class SegmentedPill(QFrame):
    def __init__(self, options, current, callback, *, key, hints=None, detail=None, tooltips=None):
        super().__init__()
        self.setProperty("role", "segmentTrack")
        layout = row(self, 2)
        layout.setContentsMargins(2, 2, 2, 2)
        self.buttons = []
        self._values = []
        self._callback = callback
        self._group = QButtonGroup(self)
        self._group.setExclusive(False)
        for value, text in options:
            button = SpiritPillButton(text, checked=current == value, role="segment",
                                      name=f"{key}_{value}", hint=hints(value) if hints else text,
                                      detail=detail(value) if detail else "")
            button.clicked.connect(lambda checked=False, b=button, v=value: None if b.isChecked() else callback(v))
            button.setAccessibleName(text)
            if tooltips is not None:
                tip = tooltips(value) if callable(tooltips) else tooltips.get(value, "")
                if tip:
                    button.setToolTip(tip)
                    button.setAccessibleDescription(tip)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            button.installEventFilter(self)
            self._group.addButton(button)
            layout.addWidget(button, 1)
            self.buttons.append(button)
            self._values.append(value)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.KeyPress and watched in self.buttons:
            key = event.key()
            if key in (Qt.Key.Key_Left, Qt.Key.Key_Right) and self.isEnabled():
                idx = self.buttons.index(watched)
                step = -1 if key == Qt.Key.Key_Left else 1
                nxt = (idx + step) % len(self.buttons)
                target = self.buttons[nxt]
                if target.isEnabled():
                    target.setFocus(Qt.FocusReason.OtherFocusReason)
                    if not target.isChecked():
                        self._callback(self._values[nxt])
                event.accept()
                return True
        return super().eventFilter(watched, event)

    def set_current(self, current):
        for button, value in zip(self.buttons, self._values):
            button.setChecked(value == current)


class QuitButton(SpiritPillButton):
    armed_changed = Signal(bool)

    def __init__(self, theme, quit_app):
        super().__init__("退出", self._activate, name="quit", theme=theme,
                         hint="暂别桌面灵伴 · 点击进入退出确认",
                         detail="安全保存当前坐标、形态与设置并结束驻留进程")
        self.setAccessibleName("退出桌面灵伴")
        self.setFixedSize(54, 24)
        self.armed = False
        self._quit_app = quit_app
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(3000)
        self._timer.timeout.connect(self.disarm)
        self._countdown = QVariantAnimation(self)
        self._countdown.setDuration(self._timer.interval())
        self._countdown.setStartValue(1.0)
        self._countdown.setEndValue(0.0)
        self._countdown.valueChanged.connect(lambda _: self.update())
        self._show_countdown = False

    def _activate(self):
        if self.armed:
            confirm = self._timer.remainingTime() > 0
            self.disarm()
            if confirm:
                self._quit_app()
                return
        self.armed = True
        self.setText("再点退出")
        self.setAccessibleName("再点退出桌面灵伴")
        self.setFixedWidth(78)
        self._timer.start()
        self._show_countdown = not reduced_motion()
        if self._show_countdown:
            self._countdown.start()
        self.armed_changed.emit(True)
        self.update()

    def disarm(self):
        if not self.armed:
            return
        self.armed = False
        self._timer.stop()
        self._countdown.stop()
        self._show_countdown = False
        self.setText("退出")
        self.setAccessibleName("退出桌面灵伴")
        self.setFixedWidth(54)
        self.armed_changed.emit(False)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        theme = self.theme
        if self.armed:
            ink, fill, line = theme.armed_fg, theme.armed_bg, theme.armed_line
        elif self.underMouse() or self.hasFocus():
            ink, fill, line = theme.danger_fg, theme.danger_bg, theme.danger_line
        else:
            ink, fill, line = theme.muted, theme.panel, theme.panel
        painter.setPen(QPen(QColor(ink if self.hasFocus() else line), 1))
        painter.setBrush(QColor(fill))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 6, 6)
        font = QFont(self.font())
        font.setPixelSize(12)
        painter.setFont(font)
        painter.setPen(QColor(ink))
        text_width = painter.fontMetrics().horizontalAdvance(self.text())
        left = (self.width() - text_width - 17) // 2
        painter.drawPixmap(left, 5, glyph("power", ink, 13, self.devicePixelRatioF()))
        painter.drawText(QRect(left + 17, 0, text_width, self.height()), LEFT, self.text())
        if self.armed and self._show_countdown:
            width = (self.width() - 12) * float(self._countdown.currentValue())
            painter.fillRect(QRectF(6, self.height()-3, width, 2), QColor(ink))


class WhisperBar(QWidget):
    def __init__(self, theme, expanded, toggle_detail, *, pet_name, quit_app):
        super().__init__()
        self.expanded = expanded
        self.theme = theme
        self.pet_name = pet_name
        self._hint = ("灵犀低语", "指向控件可查看作用与参数。")
        layout = column(self, gap=3)
        self.toolbar = QWidget()
        self.toolbar.setFixedHeight(26)
        top = row(self.toolbar, gap=6)
        layout.addWidget(self.toolbar)
        message = row(gap=3)
        self.sparkle = QLabel()
        self.sparkle.setPixmap(glyph("transform", theme.accent, 11, self.devicePixelRatioF()))
        self.sparkle.setAlignment(CENTER)
        self.sparkle.setFixedWidth(11)
        message.addWidget(self.sparkle)
        self.summary = ElidedLabel("灵犀低语", "accent")
        message.addWidget(self.summary, 1)
        top.addLayout(message, 1)
        self.more = SpiritPillButton("详述", toggle_detail, role="quiet", checked=expanded,
                                     name="details", hint="展开或收起参数说明")
        self.more.setFixedSize(42, 24)
        self.more.setAccessibleName("详述")
        top.addWidget(self.more)
        divider = QFrame()
        divider.setProperty("role", "rule")
        divider.setFixedSize(1, 14)
        top.addWidget(divider, 0, Qt.AlignmentFlag.AlignVCenter)
        self.quit_button = QuitButton(theme, quit_app)
        top.addWidget(self.quit_button)
        self.quit_button.armed_changed.connect(self._render_hint)
        self.technical = label("", "caption", wrap=True)
        self.technical.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.details_area = QScrollArea()
        self.details_area.setWidgetResizable(True)
        self.details_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.details_area.setWidget(self.technical)
        layout.addWidget(self.details_area)
        self.set_compact(False)
        self._render_hint()

    def _details_height(self, compact, width=None):
        line_h = self.technical.fontMetrics().lineSpacing()
        max_h = line_h * (2 if compact else 4) + 4
        if not self.expanded:
            return max_h
        avail = (width if width is not None else self.details_area.viewport().width()) - 2
        if avail <= 20:
            avail = 290
        needed = self.technical.heightForWidth(avail)
        if needed <= 0:
            needed = line_h
        return max(line_h + 4, min(max_h, needed + 4))

    def preferred_height(self, *, compact=False, width=None):
        details = self.layout().spacing() + self._details_height(compact, width=width) if self.expanded else 0
        return self.toolbar.height() + details

    def set_compact(self, compact, *, width=None):
        self._compact = compact
        self._width_hint = width
        self.details_area.setFixedHeight(self._details_height(compact, width=width))

    def set_hint(self, summary, detail):
        self._hint = summary, detail
        self._render_hint()

    def _render_hint(self, *_):
        summary, detail = self._hint
        self.sparkle.setVisible(not self.quit_button.armed)
        if self.quit_button.armed:
            summary = f"再点一次暂别{self.pet_name} · 3秒后自动取消"
            detail = self.quit_button.detail
            new_state = "armed"
        else:
            new_state = ""
        if self.summary.property("whisperState") != new_state:
            self.summary.setProperty("whisperState", new_state)
            self.summary.style().unpolish(self.summary)
            self.summary.style().polish(self.summary)
        self.summary.setText(summary)
        self.technical.setText(detail or summary)
        self.details_area.setVisible(self.expanded)
        if self.expanded:
            self.details_area.setFixedHeight(
                self._details_height(getattr(self, "_compact", False), width=getattr(self, "_width_hint", None))
            )
        self.details_area.verticalScrollBar().setValue(0)


class FlowLayout(QLayout):
    """Wrap variable-width action labels at the actual available width."""
    def __init__(self, parent=None, spacing=5):
        super().__init__(parent)
        self._items = []
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(spacing)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        return self._items[index] if 0 <= index < self.count() else None

    def takeAt(self, index):
        return self._items.pop(index) if 0 <= index < self.count() else None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._arrange(QRect(0, 0, width, 0), False)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._arrange(rect, True)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        return size

    def _arrange(self, rect, apply):
        x, y, line = rect.x(), rect.y(), 0
        for item in self._items:
            size = item.sizeHint()
            size.setWidth(min(size.width(), rect.width()))
            if line and x + size.width() > rect.x() + rect.width():
                x, y, line = rect.x(), y + line + self.spacing(), 0
            if apply:
                item.setGeometry(QRect(QPoint(x, y), size))
            x += size.width() + self.spacing()
            line = max(line, size.height())
        return y - rect.y() + line


TIER_NAMES = {"standard": "轻享", "hd": "原画", "uhd": "母带"}
TIER_SUMMARIES = {
    "standard": "低帧率 · 轻量分辨率 · 省空间流畅随行",
    "hd": "24 帧 · 动漫原片高精 · 日常主力画质",
    "uhd": "60 帧 · 4K 母带超分 · 放大至 300% 依然清晰不糊",
}


def tier_tooltip(
    tier: str,
    entry=None,
    *,
    installed: bool = False,
    active: bool = False,
    has_update: bool = False,
    local_bytes: int = 0,
    action_hint: str = "",
    size_formatter=None,
) -> str:
    """Format rich hover details for a compact Standard/HD/UHD tier button."""
    name = TIER_NAMES.get(tier, tier)
    header = [name]
    if entry is not None:
        fps = getattr(entry, "fps", 0)
        if fps:
            header.append(f"{fps} FPS")
        resolution = str(getattr(entry, "resolution", "") or "").strip()
        if resolution:
            header.append(resolution)
        version = str(getattr(entry, "version", "") or "").strip()
        if version:
            header.append(f"v{version}")
    lines = [" · ".join(header)]

    meta = []
    if size_formatter is not None:
        remote_size = int(getattr(entry, "size_bytes", 0) or 0) if entry is not None else 0
        if remote_size and (not installed or has_update):
            meta.append(f"下载大小：{size_formatter(remote_size)}")
        elif local_bytes:
            meta.append(f"本地占用：{size_formatter(local_bytes)}")
        elif remote_size:
            meta.append(f"资源体积：{size_formatter(remote_size)}")
    if active:
        meta.append("状态：当前使用中")
    elif has_update:
        meta.append("状态：有新版可更新")
    elif installed:
        meta.append("状态：已安装")
    else:
        meta.append("状态：云端按需下载")
    if meta:
        lines.append(" · ".join(meta))

    summary = TIER_SUMMARIES.get(tier, "")
    if summary:
        lines.append(summary)
    description = str(getattr(entry, "description", "") or "").strip() if entry is not None else ""
    if description:
        lines.append(description)
    if action_hint:
        lines.append(action_hint)
    return "\n".join(lines)


class ScaleControl(QWidget):
    """Continuous 50%-300% pet scale control with slider, numeric spinbox, and quick presets."""

    hinted = Signal(str, str)

    def __init__(
        self,
        current: int,
        scale_label,
        on_commit,
        *,
        on_preview=None,
        on_cancel=None,
        instance=None,
        presets=(100, 150, 200, 300),
        minimum: int = 50,
        maximum: int = 300,
        compact: bool = False,
        show_presets: bool = True,
        parent=None,
    ):
        super().__init__(parent)
        self._scale_label = scale_label
        self._on_commit = on_commit
        self._on_preview = on_preview
        self._on_cancel = on_cancel
        self._instance = instance
        self._screen = None
        self._geometry_connection = None
        self._preview_active = False
        self._cancelled_slider_drag = False
        self._retired = False
        self._minimum = minimum
        self._maximum = maximum
        self._compact = compact
        self._last_committed = min(maximum, max(minimum, int(current)))
        self._commit_timer = QTimer(self)
        self._commit_timer.setSingleShot(True)
        self._commit_timer.setInterval(200)
        self._commit_timer.timeout.connect(self._flush_debounced_commit)

        outer = column(self, 0, 5 if compact else 8)

        bar = row(gap=6 if compact else 10)
        if compact:
            bar.addWidget(label("大小", "caption"))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setObjectName("scaleSlider")
        self.slider.setAccessibleName("灵伴大小滑块")
        self.slider.setRange(minimum, maximum)
        self.slider.setSingleStep(5)
        self.slider.setPageStep(25)
        self.slider.setValue(self._last_committed)
        self.slider.setCursor(Qt.CursorShape.PointingHandCursor)
        bar.addWidget(self.slider, 1)

        self.spinbox = QSpinBox()
        self.spinbox.setObjectName("scaleSpinBox")
        self.spinbox.setAccessibleName("灵伴大小百分比")
        self.spinbox.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.spinbox.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.spinbox.setRange(minimum, maximum)
        self.spinbox.setSingleStep(5)
        self.spinbox.setSuffix("%")
        self.spinbox.setKeyboardTracking(False)
        self.spinbox.setValue(self._last_committed)
        self.spinbox.setFixedWidth(56 if compact else 64)
        bar.addWidget(self.spinbox)

        self.pixel_label = None
        if not compact:
            self.pixel_label = label("", "caption")
            self.pixel_label.setObjectName("scalePixelLabel")
            bar.addWidget(self.pixel_label)
        outer.addLayout(bar)

        self.presets = None
        if show_presets:
            self.presets = SegmentedPill(
                [(p, f"{p}%") for p in presets],
                self._last_committed,
                self._commit,
                key="scale",
                hints=lambda p: f"缩放至 {p}%",
                detail=lambda p: f"当前形态 {scale_label(p)} 像素。",
                tooltips=lambda p: f"快捷缩放至 {p}%（当前形态 {scale_label(p)} 像素）",
            )
            for btn in self.presets.buttons:
                btn.hinted.connect(self.hinted.emit)
            outer.addWidget(self.presets)
        self.quality_hint = label("当前画质在高分屏放大后可能偏软，建议切换至「母带」画质", "caption", wrap=True)
        self.quality_hint.setObjectName("scaleQualityHint")
        outer.addWidget(self.quality_hint)

        self.slider.sliderMoved.connect(self._on_slider_moved)
        self.slider.sliderReleased.connect(self._on_slider_released)
        self.slider.valueChanged.connect(self._on_slider_value_changed)
        self.spinbox.valueChanged.connect(self._on_spinbox_changed)
        self.slider.installEventFilter(self)
        self.spinbox.installEventFilter(self)
        if instance is not None:
            instance.window.installEventFilter(self)
            instance.contextCommitted.connect(self._refresh_quality)
        self._update_readout(self._last_committed)

    def _tooltip_for(self, value: int) -> str:
        return (
            f"拖动滑块或输入 {self._minimum}%–{self._maximum}% 调整灵伴大小"
            f"（当前 {value}% · {self._scale_label(value)} 像素）"
        )

    def _refresh_quality(self):
        self._update_readout(self.spinbox.value())

    def _update_readout(self, value: int) -> None:
        if self._instance is not None and self._instance.is_closing:
            return
        tip = self._tooltip_for(value)
        self.slider.setToolTip(tip)
        self.spinbox.setToolTip(tip)
        if self.presets is not None:
            self.presets.set_current(value)
        if self.pixel_label is not None:
            self.pixel_label.setText(f"{self._scale_label(value)} px")
        screen = self._instance.window.screen() if self._instance is not None else None
        if screen is not self._screen:
            if self._geometry_connection is not None:
                QObject.disconnect(self._geometry_connection)
                self._geometry_connection = None
            self._screen = screen
            if screen is not None:
                self._geometry_connection = screen.geometryChanged.connect(self._refresh_quality)
        is_4k = False
        if screen is not None:
            geometry = screen.geometry()
            dpr = screen.devicePixelRatio()
            pw, ph = round(geometry.width() * dpr), round(geometry.height() * dpr)
            is_4k = max(pw, ph) >= 3840 and min(pw, ph) >= 2160
        self.quality_hint.setVisible(is_4k and value >= 200 and self._instance.catalog.pack_tier != "uhd")

    def _on_slider_moved(self, value: int) -> None:
        if self._retired:
            return
        with QSignalBlocker(self.spinbox):
            self.spinbox.setValue(value)
        self._update_readout(value)
        self.hinted.emit(f"缩放至 {value}%", f"当前形态 {self._scale_label(value)} 像素。")
        if self._on_preview is not None and not self._retired:
            self._preview_active = True
            self._on_preview(value)

    def _on_slider_released(self) -> None:
        self._commit_timer.stop()
        self._commit(self.slider.value())

    def _on_slider_value_changed(self, value: int) -> None:
        if self.slider.isSliderDown():
            return
        with QSignalBlocker(self.spinbox):
            self.spinbox.setValue(value)
        self._update_readout(value)
        if self._on_preview is not None and not self._retired:
            self._preview_active = True
            self._on_preview(value)
        self._commit_timer.start()

    def _flush_debounced_commit(self) -> None:
        if not self._retired and not self.slider.isSliderDown():
            self._commit(self.slider.value())

    def _on_spinbox_changed(self, value: int) -> None:
        self._commit_timer.stop()
        with QSignalBlocker(self.slider):
            self.slider.setValue(value)
        self._update_readout(value)
        self._commit(value)

    def sync_value(self, value: int) -> None:
        """Update control to reflect an external scale change without interrupting drags."""
        if self._retired or self.slider.isSliderDown() or self._commit_timer.isActive():
            return
        clamped = min(self._maximum, max(self._minimum, int(value)))
        self._last_committed = clamped
        with QSignalBlocker(self.slider), QSignalBlocker(self.spinbox):
            if self.slider.value() != clamped:
                self.slider.setValue(clamped)
            if self.spinbox.value() != clamped:
                self.spinbox.setValue(clamped)
        self._update_readout(clamped)

    def _commit(self, value: int) -> None:
        if self._retired:
            return
        self._commit_timer.stop()
        clamped = min(self._maximum, max(self._minimum, int(value)))
        was_previewing = self._preview_active
        self._preview_active = False
        with QSignalBlocker(self.slider):
            self.slider.setValue(clamped)
        with QSignalBlocker(self.spinbox):
            self.spinbox.setValue(clamped)
        self._update_readout(clamped)
        if clamped == self._last_committed:
            if was_previewing:
                self._on_commit(clamped)
            return
        self._last_committed = clamped
        self._on_commit(clamped)

    def retire(self) -> None:
        """Deactivate the control while it is still attached to its surface."""
        self._commit_timer.stop()
        self._retired = True
        self._cancel_preview()

    def _cancel_preview(self) -> bool:
        self._commit_timer.stop()
        was_previewing = self._preview_active
        was_dragging = self.slider.isSliderDown()
        if not (was_previewing or was_dragging):
            return False
        self._preview_active = False
        self._cancelled_slider_drag = was_dragging
        with QSignalBlocker(self.slider), QSignalBlocker(self.spinbox):
            self.slider.setSliderDown(False)
            self.slider.setValue(self._last_committed)
            self.spinbox.setValue(self._last_committed)
        self._update_readout(self._last_committed)
        if was_previewing and self._on_cancel is not None:
            self._on_cancel()
        return True

    def hideEvent(self, event):
        self._cancel_preview()
        super().hideEvent(event)

    def eventFilter(self, watched, event):
        if self._instance is not None and watched is self._instance.window and event.type() in (
            QEvent.Type.ScreenChangeInternal, QEvent.Type.DevicePixelRatioChange,
        ):
            self._refresh_quality()
        if watched is self.slider and self._cancelled_slider_drag:
            if event.type() == QEvent.Type.MouseMove and event.buttons() & Qt.MouseButton.LeftButton:
                return True
            if event.type() in (QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonPress):
                self._cancelled_slider_drag = False
        if watched in (self.slider, self.spinbox) and self._preview_active:
            if event.type() == QEvent.Type.FocusOut:
                self._cancel_preview()
            elif event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
                self._cancel_preview()
                event.accept()
                return True
        if watched in (self.slider, self.spinbox) and event.type() in (
            QEvent.Type.Enter,
            QEvent.Type.FocusIn,
        ):
            value = self.spinbox.value()
            self.hinted.emit(
                f"调整大小（{value}%）",
                f"当前形态 {self._scale_label(value)} 像素；支持 {self._minimum}%–{self._maximum}% 滑动或直接输入数字。",
            )
        return super().eventFilter(watched, event)
