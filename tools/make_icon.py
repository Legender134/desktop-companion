"""Build the multi-size Windows application icon from the approved Silver Moon portrait."""

from __future__ import annotations

import io
import math
from pathlib import Path
import struct

from PIL import Image, ImageEnhance, ImageFilter
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE_PORTRAIT_PATH = (
    REPO_ROOT / "tools" / "assets" / "app-icon" / "yinyue_ep151_portrait.png"
)
ICON_PATH = REPO_ROOT / "src" / "shiyi_desktop_pet" / "resources" / "app.ico"
# Full Windows DPI ladder (100/125/150/175/200%) + exact Hub sidebar (30/60) & About card (42/84).
ICON_SIZES = (16, 20, 24, 30, 32, 36, 40, 42, 48, 60, 64, 72, 80, 84, 96, 256)
SQUIRCLE_EXPONENT = 4.6


def _squircle_path(rect: QRectF, exp: float = SQUIRCLE_EXPONENT, steps: int = 160) -> QPainterPath:
    cx, cy = rect.center().x(), rect.center().y()
    rx, ry = rect.width() / 2.0, rect.height() / 2.0
    path = QPainterPath()
    for i in range(steps + 1):
        theta = 2.0 * math.pi * i / steps
        ct, st = math.cos(theta), math.sin(theta)
        x = cx + rx * math.copysign(abs(ct) ** (2.0 / exp), ct)
        y = cy + ry * math.copysign(abs(st) ** (2.0 / exp), st)
        if i == 0:
            path.moveTo(x, y)
        else:
            path.lineTo(x, y)
    path.closeSubpath()
    return path


def _pil_to_qimage(image: Image.Image) -> QImage:
    rgba = image.convert("RGBA")
    data = rgba.tobytes("raw", "RGBA")
    qimage = QImage(
        data,
        rgba.width,
        rgba.height,
        rgba.width * 4,
        QImage.Format.Format_RGBA8888,
    )
    return qimage.copy()


def _qimage_to_pil(qimage: QImage) -> Image.Image:
    rgba = qimage.convertToFormat(QImage.Format.Format_RGBA8888)
    raw = bytes(rgba.constBits())
    return Image.frombytes("RGBA", (rgba.width(), rgba.height()), raw)


def _crop_and_enhance(source: Image.Image, target_px: int, icon_size: int) -> Image.Image:
    """Apply size-aware framing, clarity enhancement, and Lanczos downsampling."""
    if icon_size <= 24:
        cx, cy, side = 240, 214, 378
        contrast, color, brightness = 1.18, 1.22, 1.06
        sharp_radius, sharp_percent, sharp_threshold = 0.65, 110, 1
    elif icon_size <= 48:
        cx, cy, side = 234, 222, 408
        contrast, color, brightness = 1.10, 1.14, 1.04
        sharp_radius, sharp_percent, sharp_threshold = 0.80, 85, 2
    else:
        cx, cy, side = 230, 230, 434
        contrast, color, brightness = 1.06, 1.08, 1.03
        sharp_radius, sharp_percent, sharp_threshold = 1.00, 55, 2

    half = side // 2
    cropped = source.crop((cx - half, cy - half, cx + half, cy + half))
    enhanced = ImageEnhance.Contrast(cropped).enhance(contrast)
    enhanced = ImageEnhance.Color(enhanced).enhance(color)
    enhanced = ImageEnhance.Brightness(enhanced).enhance(brightness)
    resized = enhanced.resize((target_px, target_px), resample=Image.Resampling.LANCZOS)
    sharpened = resized.filter(
        ImageFilter.UnsharpMask(
            radius=sharp_radius,
            percent=sharp_percent,
            threshold=sharp_threshold,
        )
    )
    return sharpened.convert("RGBA")


def render_icon(size: int, *, source: Image.Image | None = None) -> Image.Image:
    """Deterministically render one RGBA icon frame at the requested pixel size."""
    if size < 1:
        raise ValueError("icon size must be positive")

    if source is None:
        with Image.open(SOURCE_PORTRAIT_PATH) as loaded:
            portrait_source = loaded.convert("RGB")
    else:
        portrait_source = source.convert("RGB")

    supersample = 2 if size >= 48 else 1
    canvas_px = size * supersample
    qimage = QImage(canvas_px, canvas_px, QImage.Format.Format_ARGB32_Premultiplied)
    qimage.fill(Qt.GlobalColor.transparent)

    painter = QPainter(qimage)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        margin_frac = 0.0 if size <= 20 else (0.032 if size <= 32 else 0.055)
        margin = canvas_px * margin_frac
        rect = QRectF(margin, margin, canvas_px - 2.0 * margin, canvas_px - 2.0 * margin)
        squircle = _squircle_path(rect)

        if size >= 48:
            shadow = _squircle_path(rect.translated(0.0, canvas_px * 0.022))
            painter.fillPath(shadow, QColor(8, 16, 18, 86))

        inner_px = max(1, int(round(rect.width())))
        portrait = _crop_and_enhance(portrait_source, inner_px, size)
        qportrait = _pil_to_qimage(portrait)

        painter.save()
        painter.setClipPath(squircle)
        painter.drawImage(rect, qportrait)

        vignette = QRadialGradient(rect.center(), rect.width() * 0.62)
        vignette.setColorAt(0.0, QColor(0, 0, 0, 0))
        vignette.setColorAt(0.68, QColor(14, 26, 29, 25))
        vignette.setColorAt(1.0, QColor(12, 24, 27, 135))
        painter.fillRect(rect, QBrush(vignette))

        if size >= 64:
            sheen = QLinearGradient(rect.topLeft(), QPointF(rect.center().x(), rect.center().y()))
            sheen.setColorAt(0.0, QColor(225, 255, 248, 38))
            sheen.setColorAt(0.45, QColor(225, 255, 248, 0))
            painter.fillRect(rect, QBrush(sheen))
        painter.restore()

        stroke_w = supersample * (1.15 if size <= 24 else 1.55 if size <= 48 else 2.6)
        rim_grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
        rim_grad.setColorAt(0.0, QColor("#B4F5EB"))
        rim_grad.setColorAt(0.45, QColor("#4FD1C5"))
        rim_grad.setColorAt(0.82, QColor("#367D7C"))
        rim_grad.setColorAt(1.0, QColor("#DFC184"))

        if size >= 30:
            outer_hairline = _squircle_path(rect.adjusted(0.5, 0.5, -0.5, -0.5))
            painter.strokePath(outer_hairline, QPen(QColor(16, 40, 44, 155), supersample * 1.0))

        inset = stroke_w * 0.5 + (supersample * 0.45 if size >= 30 else 0.0)
        bevel_path = _squircle_path(rect.adjusted(inset, inset, -inset, -inset))
        painter.strokePath(bevel_path, QPen(QBrush(rim_grad), stroke_w))
    finally:
        painter.end()

    if supersample > 1:
        qimage = qimage.scaled(
            size,
            size,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    return _qimage_to_pil(qimage)


def pack_ico(frames: list[Image.Image]) -> bytes:
    """Pack independently rendered RGBA images into a deterministic PNG-in-ICO payload."""
    payloads: list[tuple[int, int, bytes]] = []
    for frame in frames:
        rgba = frame.convert("RGBA")
        buf = io.BytesIO()
        rgba.save(buf, format="PNG", compress_level=9)
        payloads.append((rgba.width, rgba.height, buf.getvalue()))

    header = struct.pack("<HHH", 0, 1, len(payloads))
    offset = 6 + 16 * len(payloads)
    directory = bytearray()
    blobs = bytearray()
    for width, height, png_bytes in payloads:
        directory.extend(
            struct.pack(
                "<BBBBHHII",
                0 if width >= 256 else width,
                0 if height >= 256 else height,
                0,
                0,
                1,
                32,
                len(png_bytes),
                offset,
            )
        )
        blobs.extend(png_bytes)
        offset += len(png_bytes)
    return header + bytes(directory) + bytes(blobs)


def build_ico_bytes(sizes: tuple[int, ...] = ICON_SIZES) -> bytes:
    """Render every optical icon size and return deterministic ICO file bytes."""
    with Image.open(SOURCE_PORTRAIT_PATH) as loaded:
        source = loaded.convert("RGB")
    frames = [render_icon(size, source=source) for size in sizes]
    return pack_ico(frames)


def build_icon() -> None:
    """Generate the multi-size Windows application ICO at ICON_PATH."""
    ICON_PATH.parent.mkdir(parents=True, exist_ok=True)
    ICON_PATH.write_bytes(build_ico_bytes())


if __name__ == "__main__":
    build_icon()
