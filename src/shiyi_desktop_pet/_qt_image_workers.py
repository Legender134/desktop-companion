"""Run large worker-side QImage pixel operations without monopolizing Python's GIL.

PySide releases the GIL for QImageReader.read(), but its QImage copy, conversion
and smooth-scale bindings hold it. On Windows x64 call the same public methods
in the shipped Qt library through ctypes (which releases the GIL). Other Qt
builds use PySide's implementation.
"""

import ctypes
from pathlib import Path
import sys
import sysconfig

from PySide6 import QtGui, __version__ as pyside_version
from PySide6.QtCore import QByteArray, QMetaType, Qt, qVersion
from PySide6.QtGui import QColor, QImage, QPainter
from shiboken6 import getCppPointer


class _QtImageOperations:
    def __init__(self):
        image_type = QMetaType(QMetaType.Type.QImage)
        if ctypes.sizeof(ctypes.c_void_p) != 8 or (image_type.sizeOf(), image_type.alignOf()) != (24, 8):
            raise ValueError("unsupported QImage layout")
        self.storage = ctypes.c_uint64 * 3
        self.library = ctypes.CDLL(str(Path(QtGui.__file__).with_name("Qt6Gui.dll")))
        pointer, integer = ctypes.c_void_p, ctypes.c_int
        self.convert = self._method("?convertTo@QImage@@QEAAXW4Format@1@V?$QFlags@W4ImageConversionFlag@Qt@@@@@Z",
                                    None, pointer, integer, integer)
        self.copy = self._method("?copy@QImage@@QEBA?AV1@HHHH@Z",
                                 None, pointer, pointer, integer, integer, integer, integer)
        self.scale = self._method("?scaled@QImage@@QEBA?AV1@HHW4AspectRatioMode@Qt@@W4TransformationMode@3@@Z",
                                  None, pointer, pointer, integer, integer, integer, integer)
        self.move = self._method("??4QImage@@QEAAAEAV0@$$QEAV0@@Z", None, pointer, pointer)
        self.destroy = self._method("??1QImage@@UEAA@XZ", None, pointer)
        self._draw = self._method(
            "?drawImage@QPainter@@QEAAXHHAEBVQImage@@HHHHV?$QFlags@W4ImageConversionFlag@Qt@@@@@Z",
            None, pointer, integer, integer, pointer, integer, integer, integer, integer, integer,
        )
        self._bits = self._method("?constBits@QImage@@QEBAPEBEXZ", pointer, pointer)

    def _method(self, name, result, *args):
        method = getattr(self.library, name)
        method.restype = result
        method.argtypes = args
        return method

    def premultiply(self, image):
        self.convert(getCppPointer(image)[0], QImage.Format.Format_ARGB32_Premultiplied.value, 0)

    @staticmethod
    def empty_strip(
        width: int, height: int, *, padded: bool, storage: QByteArray | None = None,
    ) -> QImage | None:
        """Back a strip with owned storage, adding one full stride for scaled views."""
        stride = width * 4
        try:
            size = (height + int(padded)) * stride
            block = storage if storage is not None else QByteArray()
            if block.isEmpty():
                # resize alone can round growth up to the next power of two.
                block.reserve(size)
                block.resize(size)
            if block.size() != size:
                return None
            if storage is None:
                data = memoryview(block)
            else:
                # Slices retain the original exporter, not their parent view.
                # A fresh exporter per use also accounts for shallow QImage copies.
                exporter = (ctypes.c_ubyte * size).from_buffer(block)
                data = memoryview(exporter).cast("B")
        except (MemoryError, OverflowError):
            return None
        if len(data) != size:
            return None
        if padded:
            data[-stride:] = bytes(stride)
        # PySide retains the buffer for the lifetime of the QImage data, including
        # shallow copies. Keep the full view available on the original wrapper.
        result = QImage(data, width, height, stride, QImage.Format.Format_ARGB32_Premultiplied)
        if result.isNull():
            return None
        result._strip_storage = data
        if storage is not None:
            result._strip_block = storage
        return result

    def padded_strip(self, source: QImage) -> QImage | None:
        """Premultiply into owned storage with room for the final view's full stride."""
        if source.format() != QImage.Format.Format_ARGB32 or source.devicePixelRatio() != 1:
            return None
        width, height = source.width(), source.height()
        result = self.empty_strip(width, height, padded=True)
        if result is None:
            return None
        painter = QPainter(result)
        if not painter.isActive():
            return None
        try:
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            self._draw(getCppPointer(painter)[0], 0, 0, getCppPointer(source)[0], 0, 0, width, height, 0)
        finally:
            painter.end()
        return result

    def strip_bits(self, image: QImage) -> memoryview:
        data = getattr(image, "_strip_storage", None)
        if (data is not None and self._bits(getCppPointer(image)[0])
                == ctypes.addressof(ctypes.c_char.from_buffer(data))):
            return data
        # A detach or replacement invalidates the backing allocation's association.
        return image.constBits()

    def pixels(self, method, source, *args):
        # MSVC x64 passes the storage for a by-value QImage result immediately
        # after 'this'. Qt constructs the result there. Move it into a normal
        # PySide-owned image and destroy the moved-from object exactly once.
        frame = QImage()
        storage = self.storage()
        address = ctypes.addressof(storage)
        method(getCppPointer(source)[0], address, *args)
        try:
            self.move(getCppPointer(frame)[0], address)
        finally:
            self.destroy(address)
        return frame


def _verified_runtime() -> bool:
    return (
        sys.platform == "win32"
        and sysconfig.get_platform() == "win-amd64"
        and qVersion() == pyside_version == "6.11.1"
    )


def _load():
    if _verified_runtime():
        try:
            return _QtImageOperations()
        except (OSError, AttributeError, ValueError):
            pass
    return None


image_operations = _load()


def verify_native_image_operations() -> bool:
    """Verify the pinned native bridge in the packaged application's self-test."""
    if not _verified_runtime():
        return False
    ops = image_operations
    if ops is None:
        raise ValueError("native QImage bridge did not activate on the verified runtime")
    image = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.blue)
    image.setPixelColor(2, 1, QColor(0, 255, 0, 128))
    crop = ops.pixels(ops.copy, image, 1, 1, 2, 3)
    if crop.isNull() or crop != image.copy(1, 1, 2, 3):
        raise ValueError("native QImage bridge copy failed")
    aspect = Qt.AspectRatioMode.IgnoreAspectRatio
    transform = Qt.TransformationMode.SmoothTransformation
    scaled = ops.pixels(ops.scale, crop, 3, 2, aspect.value, transform.value)
    if scaled.isNull() or scaled != crop.scaled(3, 2, aspect, transform):
        raise ValueError("native QImage bridge smooth scale failed")
    padded = ops.padded_strip(image.convertToFormat(QImage.Format.Format_ARGB32))
    if padded is None or padded != image or len(ops.strip_bits(padded)) != 5 * image.bytesPerLine():
        raise ValueError("native QImage bridge padded premultiplication failed")
    return True
