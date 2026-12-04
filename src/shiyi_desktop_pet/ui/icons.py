"""A 24-unit line icon family, rasterized at the paint device's actual DPR."""

from functools import lru_cache
from math import ceil

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QIconEngine, QPainter, QPainterPath, QPen, QPixmap


_NOTE_STROKES = [((8, 17), (8, 6), (18, 4), (18, 15)), ((8, 9), (18, 7))]

_STROKES = {
    "gallery": [((3, 17), (8, 12), (12, 16), (16, 10), (21, 15))],
    "actions": [((9, 6), (18, 12), (9, 18), (9, 6))],
    "compass": [((15.5, 8), (13, 14), (8.5, 16), (11, 10), (15.5, 8))],
    "behavior": [((4, 7), (8, 7)), ((13, 7), (20, 7)), ((4, 17), (13, 17)), ((18, 17), (20, 17))],
    "display": [((12, 17), (12, 21)), ((8, 21), (16, 21))],
    "hub": [((9, 4), (9, 20)), ((12, 9), (17, 9)), ((12, 13), (16, 13))],
    "volume": [((3, 9), (7, 9), (12, 5), (12, 19), (7, 15), (3, 15), (3, 9))],
    "mute": [((3, 9), (7, 9), (12, 5), (12, 19), (7, 15), (3, 15), (3, 9)),
             ((16, 9), (21, 15)), ((21, 9), (16, 15))],
    "pin": [((9, 3), (19, 7), (16, 9), (14, 14), (15, 17), (5, 13), (9, 12), (11, 6), (9, 3)),
            ((10, 15), (7, 21))],
    "center": [((12, 2), (12, 6)), ((12, 18), (12, 22)), ((2, 12), (6, 12)), ((18, 12), (22, 12))],
    "random": [((3, 7), (6, 7), (15, 17), (21, 17)), ((18, 14), (21, 17), (18, 20)),
               ((3, 17), (6, 17), (9, 14)), ((13, 9), (15, 7), (21, 7)), ((18, 4), (21, 7), (18, 10))],
    "showcase": [((4, 5), (20, 5), (20, 17), (4, 17), (4, 5)), ((9.5, 8), (14.5, 11), (9.5, 14), (9.5, 8)),
                 ((8, 20), (16, 20))],
    "transform": [((12, 2), (14.5, 9.5), (21, 12), (14.5, 14.5), (12, 22), (9.5, 14.5), (3, 12), (9.5, 9.5), (12, 2))],
    "lock": [], "unlock": [],
    "left": [((14, 6), (8, 12), (14, 18))], "right": [((10, 6), (16, 12), (10, 18))],
    "idle": [((8, 6), (8, 18)), ((16, 6), (16, 18))],
    "wander": [((3, 17), (8, 11), (12, 14), (20, 5)), ((14, 5), (20, 5), (20, 11))],
    "gaze": [], "info": [((12, 11), (12, 17)), ((12, 7), (12, 7.5))],
    "check": [((4, 12), (9, 17), (20, 6))], "more": [((6, 9), (12, 15), (18, 9))],
    "restore": [((3, 4), (3, 10), (9, 10))],
    "folder": [((3, 18), (3, 5), (9, 5), (12, 8), (21, 8), (21, 18), (3, 18))],
    "exit": [((10, 4), (4, 4), (4, 20), (10, 20)), ((9, 12), (21, 12)), ((16, 7), (21, 12), (16, 17))],
    "sound": [((8, 17), (8, 6), (18, 4), (18, 15))],
    "power": [((12, 2.5), (12, 11.5))],
    "note_on": _NOTE_STROKES,
    "note_muted": _NOTE_STROKES,
    "sliders": [((3, 6), (7, 6)), ((11, 6), (21, 6)), ((9, 3), (9, 9)),
                ((3, 12), (14, 12)), ((18, 12), (21, 12)), ((16, 9), (16, 15)),
                ((3, 18), (7, 18)), ((11, 18), (21, 18)), ((9, 15), (9, 21))],
    "keys": [((6, 10), (7, 10)), ((10, 10), (11, 10)), ((14, 10), (15, 10)), ((8, 14), (15, 14))],
    "book": [((4, 4), (16, 4), (20, 8), (20, 20), (4, 20), (4, 4)), ((8, 10), (15, 10)), ((8, 14), (16, 14))],
    "leaf": [((5, 20), (15, 9))],
    "update": [((16, 4), (20, 4), (20, 8)), ((8, 20), (4, 20), (4, 16))],
    "download": [((12, 4), (12, 15)), ((8, 11), (12, 15), (16, 11)), ((4, 17), (4, 20), (20, 20), (20, 17))],
    "feedback": [((4, 5), (20, 5), (20, 16), (11, 16), (7, 20), (7, 16), (4, 16), (4, 5)),
                 ((8, 9.5), (16, 9.5)), ((8, 12.5), (13.5, 12.5))],
}


@lru_cache(maxsize=None)
def _path(name: str) -> QPainterPath:
    path = QPainterPath()
    for points in _STROKES[name]:
        path.moveTo(*points[0])
        for point in points[1:]:
            path.lineTo(*point)
    if name in {"gallery", "display", "hub", "keys"}:
        path.addRoundedRect(QRectF(2.5, 4.5, 19, 12 if name == "display" else 15), 2, 2)
    if name == "gallery":
        path.addEllipse(QPointF(8, 8), 1, 1)
    if name in {"center", "compass", "info"}:
        radius = 7 if name == "center" else 9
        path.addEllipse(QPointF(12, 12), radius, radius)
    if name == "center":
        path.addEllipse(QPointF(12, 12), 2, 2)
    if name == "behavior":
        for x, y in ((10.5, 7), (15.5, 17)):
            path.addEllipse(QPointF(x, y), 2.5, 2.5)
    if name == "volume":
        for x, y, bend in ((15, 8, 4), (18, 5, 7)):
            path.moveTo(x, y)
            path.quadTo(x + bend, 12, x, 24 - y)
    if name in {"lock", "unlock"}:
        path.addRoundedRect(QRectF(5, 10, 14, 11), 2, 2)
        path.moveTo(8, 10)
        path.lineTo(8, 7)
        path.cubicTo(8, 1, 16, 1, 16, 7)
        if name == "lock":
            path.lineTo(16, 10)
    if name == "gaze":
        path.moveTo(2, 12)
        path.cubicTo(8, 2, 16, 2, 22, 12)
        path.cubicTo(16, 22, 8, 22, 2, 12)
        path.addEllipse(QPointF(12, 12), 3, 3)
    if name == "restore":
        path.arcMoveTo(QRectF(4, 4, 16, 16), 160)
        path.arcTo(QRectF(4, 4, 16, 16), 160, -295)
    if name == "update":
        path.arcMoveTo(QRectF(4, 4, 16, 16), 155)
        path.arcTo(QRectF(4, 4, 16, 16), 155, -125)
        path.arcMoveTo(QRectF(4, 4, 16, 16), 335)
        path.arcTo(QRectF(4, 4, 16, 16), 335, -125)
    if name == "sound":
        for x, y in ((6, 17), (16, 15)):
            path.addEllipse(QPointF(x, y), 2, 1.5)
    if name == "power":
        circle = QRectF(3.5, 4, 17, 17)
        path.arcMoveTo(circle, 131)
        path.arcTo(circle, 131, 278)
    if name == "leaf":
        path.moveTo(6, 17)
        path.cubicTo(2, 8, 10, 4, 20, 3)
        path.cubicTo(19, 15, 15, 20, 6, 17)
    return path


@lru_cache(maxsize=192)
def glyph(name: str, color: str, size: int, dpr: float) -> QPixmap:
    pixels = max(1, ceil(size * dpr))
    pix = QPixmap(pixels, pixels)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.scale(pixels / 24, pixels / 24)
    p.setPen(QPen(QColor(color), 2.75 if name == "power" else 1.5, Qt.PenStyle.SolidLine,
                  Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    p.drawPath(_path(name))
    if name in {"note_on", "note_muted"}:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color))
        for x, y in ((5.8, 17.8), (15.8, 15.8)):
            p.drawEllipse(QPointF(x, y), 3, 2)
    if name == "note_muted":
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
        p.setPen(QPen(QColor(color), 5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(3.5, 3.5), QPointF(20.5, 20.5))
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        p.setPen(QPen(QColor(color), 2.75, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(3.5, 3.5), QPointF(20.5, 20.5))
    p.end()
    pix.setDevicePixelRatio(dpr)
    return pix


class _LineIcon(QIconEngine):
    def __init__(self, name, color):
        super().__init__()
        self.name, self.color = name, color

    def clone(self):
        return _LineIcon(self.name, self.color)

    def scaledPixmap(self, size, mode, state, scale):
        return glyph(self.name, self.color, min(size.width(), size.height()), scale)

    def pixmap(self, size, mode, state):
        return self.scaledPixmap(size, mode, state, 1.)

    def paint(self, painter, rect, mode, state):
        side = min(rect.width(), rect.height())
        pix = glyph(self.name, self.color, side, painter.device().devicePixelRatioF())
        painter.drawPixmap(rect, pix)


def icon(name: str, color: str) -> QIcon:
    return QIcon(_LineIcon(name, color))
