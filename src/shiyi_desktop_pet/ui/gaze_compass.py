"""Interactive compass in the same clockwise, north-zero space as the atlas."""

from math import atan2, cos, degrees, radians, sin

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from .widgets import CENTER, fitted_image


class GazeCompassWidget(QWidget):
    directionChosen = Signal(float)

    def __init__(self, angles, theme, preview=None, parent=None):
        super().__init__(parent)
        if not angles:
            raise ValueError("the compass needs at least one direction")
        self.angles = tuple(angles)
        self.theme, self.preview = theme, preview
        self.direction = None
        self.setObjectName("gazeCompass")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(f"{len(angles)} 向注视罗盘")
        self.setAccessibleDescription("点击或拖动刻度。方向键逐格调整。")
        self.setMinimumSize(138, 147)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def sizeHint(self):
        return QSize(178, 175)

    def set_direction(self, value):
        self.direction = value
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self.theme
        center = QRectF(self.rect()).center()
        r = min(self.width(), self.height()) / 2 - 23
        def at(angle, radius):
            a = radians(angle)
            return center + QPointF(sin(a)*radius, -cos(a)*radius)
        p.setPen(QPen(QColor(t.line), 1))
        p.setBrush(QColor(t.canvas))
        p.drawEllipse(center, r+3, r+3)
        p.setBrush(QColor(t.tint))
        p.drawEllipse(center, r*.64, r*.64)
        for i, angle in enumerate(self.angles):
            major = i % max(1, len(self.angles)//8) == 0
            p.setPen(QPen(QColor(t.accent if major else t.muted), 1.5 if major else 1))
            p.drawLine(at(angle, r-(8 if major else 4)), at(angle, r))
        f = QFont(self.font())
        f.setPixelSize(10)
        p.setFont(f)
        p.setPen(QColor(t.muted))
        for angle in (0, 90, 180, 270):
            pt = at(angle, r+13)
            p.drawText(QRectF(pt.x()-15, pt.y()-8, 30, 16), CENTER, f"{angle}°")
        if self.preview:
            side = r * .86
            fitted_image(p, self.preview.avatar, QRectF(center.x()-side/2, center.y()-side/2, side, side))
        if self.direction is not None:
            a = self.direction
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(t.accent))
            p.drawPolygon(QPolygonF([at(a, r+3), at(a-7, r-12), at(a+7, r-12)]))
        if self.hasFocus():
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(t.accent), 1, Qt.PenStyle.DotLine))
            p.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 6, 6)

    def _choose(self, position):
        delta = position - QRectF(self.rect()).center()
        if abs(delta.x())+abs(delta.y()) < 4:
            return
        angle = degrees(atan2(delta.x(), -delta.y())) % 360
        nearest = min(self.angles, key=lambda n: abs((n-angle+180) % 360 - 180))
        if nearest != self.direction:
            self.set_direction(nearest)
            self.directionChosen.emit(nearest)

    def mousePressEvent(self, event):
        if self.isEnabled() and event.button() == Qt.MouseButton.LeftButton:
            self._choose(event.position())
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton:
            self._choose(event.position())
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def keyPressEvent(self, event):
        steps = {Qt.Key.Key_Left: -1, Qt.Key.Key_Down: -1, Qt.Key.Key_Right: 1, Qt.Key.Key_Up: 1}
        if event.key() not in steps:
            return super().keyPressEvent(event)
        index = self.angles.index(self.direction) if self.direction in self.angles else 0
        value = self.angles[(index+steps[event.key()]) % len(self.angles)]
        self.set_direction(value)
        self.directionChosen.emit(value)
        event.accept()
