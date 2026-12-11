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
from PySide6.QtCore import QMetaType, Qt, qVersion
from PySide6.QtGui import QColor, QImage
from shiboken6 import getCppPointer


class _QtImageOperations:
    def __init__(self):
        image_type = QMetaType(QMetaType.Type.QImage)
        if (image_type.sizeOf(), image_type.alignOf()) != (24, 8):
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

    def _method(self, name, result, *args):
        method = getattr(self.library, name)
        method.restype = result
        method.argtypes = args
        return method

    def premultiply(self, image):
        self.convert(getCppPointer(image)[0], QImage.Format.Format_ARGB32_Premultiplied.value, 0)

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
    return True
