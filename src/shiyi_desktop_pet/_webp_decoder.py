"""Optional Windows x64 strip decoder. Qt remains the reference and fallback."""

import ctypes
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QColor, QImage

from ._qt_image_workers import image_operations
from .async_preloader import _usable_logical_cpus
from .render_resources import take_strip_buffer


_DLL = Path(__file__).resolve().parent / "_native_webp" / "dc_webp.dll"


def _load():
    if image_operations is None or not _DLL.is_file():
        return None
    try:
        decode = ctypes.CDLL(str(_DLL)).dc_decode_webp_v1
    except (AttributeError, OSError):
        return None
    pointer, size, integer = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int
    decode.argtypes = (pointer, size, pointer, size, integer, integer, integer)
    decode.restype = integer
    return decode


_decode = _load()
_threaded = _usable_logical_cpus() >= 8


def available() -> bool:
    return _decode is not None


def read_strip(
    device: QIODevice, size: int, width: int, height: int, *, padded: bool,
) -> QImage | None:
    """Read from the already validated file handle. Rewind for Qt on a miss."""
    if _decode is None:
        return None
    try:
        image = _read_into_image(device, size, width, height, padded)
    except (BufferError, MemoryError):
        # A buffer export or allocation failure only disables this attempt.
        image = None
    if image is None and not device.seek(0):
        raise OSError("Cannot rewind the atlas for Qt decoding")
    return image


def _read_into_image(device: QIODevice, size: int, width: int, height: int, padded: bool) -> QImage | None:
    storage = take_strip_buffer((height + int(padded)) * width * 4)
    if padded or storage is not None:
        image = image_operations.empty_strip(width, height, padded=padded, storage=storage)
        if image is None:
            return None
        pixels = image._strip_storage
    else:
        image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
        if image.isNull() or image.bytesPerLine() != width * 4:
            return None
        pixels = image.bits()
    encoded = device.read(size)
    if size > 0 and len(encoded) == size and _decode(
        ctypes.byref(ctypes.c_char.from_buffer(encoded)), size,
        ctypes.byref(ctypes.c_char.from_buffer(pixels)), len(pixels), width, height, _threaded,
    ):
        return image
    return None


def verify() -> bool:
    """Exercise sparse spans and compare their edges against the packaged Qt plugin."""
    if image_operations is None or not _DLL.is_file():
        return False
    if not available():
        raise ValueError("The packaged WebP decoder did not load")
    # Cross a 128-pixel span, a macroblock row and the last odd column.
    source = QImage(769, 19, QImage.Format.Format_ARGB32)
    source.fill(0)
    for y in range(source.height()):
        for x in range(17):
            color = QColor(x * 11, y * 13, 255 - x, (x + (y & 1)) * 15)
            source.setPixelColor(248 + x, y, color)
            source.setPixelColor(source.width() - 17 + x, y, color)
    buffer = QBuffer()
    if not buffer.open(QIODevice.OpenModeFlag.ReadWrite) or not source.save(buffer, "WEBP", 85):
        raise ValueError("Cannot create the WebP decoder self-test image")
    buffer.seek(0)
    expected = QImage.fromData(buffer.data()).convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    actual = read_strip(buffer, buffer.size(), source.width(), source.height(), padded=True)
    if actual is None or actual != expected:
        raise ValueError("WebP strip pixels differ from the Qt reference")
    return True
