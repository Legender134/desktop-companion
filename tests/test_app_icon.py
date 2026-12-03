import importlib.util
import math
from pathlib import Path
import sys

import pytest
from PIL import Image
from PySide6.QtCore import QRect
from PySide6.QtGui import QColor, QIcon, QImage

from shiyi_desktop_pet.resource_locator import resource_path
from shiyi_desktop_pet.tray_controller import _icon_from_companion_image


def _load_make_icon():
    path = Path(__file__).resolve().parents[1] / "tools" / "make_icon.py"
    spec = importlib.util.spec_from_file_location("_test_make_icon", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_icon_contains_required_windows_and_hub_sizes():
    make_icon = _load_make_icon()
    with Image.open(resource_path("app.ico")) as icon:
        available = icon.ico.sizes()
    expected = {(size, size) for size in make_icon.ICON_SIZES}
    assert {(16, 16), (32, 32), (48, 48), (256, 256)} <= available
    assert available == expected


def test_static_product_icon_matches_deterministic_silver_moon_build(qapp):
    make_icon = _load_make_icon()
    icon_file = resource_path("app.ico")

    expected_bytes = make_icon.build_ico_bytes()
    actual_bytes = icon_file.read_bytes()
    assert actual_bytes == expected_bytes

    with Image.open(icon_file) as icon:
        for size in (16, 30, 32, 42, 48, 256):
            actual = icon.ico.getimage((size, size)).convert("RGBA")
            expected = make_icon.render_icon(size).convert("RGBA")
            assert actual.size == (size, size)
            assert actual.tobytes() == expected.tobytes()
            if size >= 24:
                for corner in ((0, 0), (size - 1, 0), (0, size - 1), (size - 1, size - 1)):
                    assert actual.getpixel(corner)[3] == 0

    qt_icon = QIcon(str(icon_file))
    assert not qt_icon.isNull()
    assert not qt_icon.pixmap(30, 30).isNull()
    assert not qt_icon.pixmap(256, 256).isNull()


def _alpha_bounds_by_pixel(image):
    bounds = QRect()
    for y in range(image.height()):
        for x in range(image.width()):
            if image.pixelColor(x, y).alpha():
                bounds = bounds.united(QRect(x, y, 1, 1))
    return bounds


def test_companion_icon_ignores_external_image_row_padding(qapp):
    stride = 24
    pixels = bytearray(stride * 5)
    for y in range(5):
        pixels[y * stride + 12:(y + 1) * stride] = b"\xff" * 12
    pixels[3 * stride + 7] = 255
    padded = QImage(pixels, 3, 5, stride, QImage.Format.Format_RGBA8888)
    icon = _icon_from_companion_image(padded)
    assert icon.availableSizes()[0].width() == 2
    assert icon.pixmap(2).toImage() == _icon_from_companion_image(padded.copy()).pixmap(2).toImage()


@pytest.mark.parametrize("image_format", (
    QImage.Format.Format_RGBA8888,
    QImage.Format.Format_ARGB32_Premultiplied,
    QImage.Format.Format_RGBA64,
))
def test_companion_tray_icon_matches_original_alpha_crop(qapp, image_format):
    image = QImage(13, 9, image_format)
    image.fill(QColor(30, 60, 90, 0))
    assert _icon_from_companion_image(image).isNull()
    image.setPixelColor(2, 7, QColor(80, 20, 40, 1))
    image.setPixelColor(9, 3, QColor(30, 40, 200, 255))

    source = _alpha_bounds_by_pixel(image)
    square = math.ceil(max(source.width(), source.height()) / 0.84)
    expected = QRect(
        (square - source.width()) // 2, (square - source.height()) // 2,
        source.width(), source.height(),
    )
    icon = _icon_from_companion_image(image)
    result = icon.pixmap(square, square).toImage()

    assert (result.width(), result.height()) == (square, square)
    assert _alpha_bounds_by_pixel(result) == expected
