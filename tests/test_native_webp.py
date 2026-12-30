"""The accelerated worker must preserve Qt's pixels, file checks and decode credits."""

from __future__ import annotations

import ctypes
import os
from random import Random
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QBuffer, QIODevice, Qt
from PySide6.QtGui import QColor, QImage

from shiyi_desktop_pet import _animation_atlas as atlas
from shiyi_desktop_pet import _webp_decoder as webp


def _webp(width=51, height=13, *, quality=85):
    image = QImage(width, height, QImage.Format.Format_ARGB32)
    for y in range(height):
        for x in range(width):
            image.setPixelColor(x, y, QColor(x * 7 % 256, y * 19 % 256, 255 - x % 256, (17 * x + y) % 256))
    buffer = QBuffer()
    assert buffer.open(QIODevice.OpenModeFlag.ReadWrite)
    assert image.save(buffer, "WEBP", quality)
    assert buffer.seek(0)
    return buffer


def _strip(tmp_path, *, quality=85):
    data = bytes(_webp(quality=quality).data())
    path = tmp_path / "row.webp"
    path.write_bytes(data)
    definition = SimpleNamespace(key="wide", cell_width=17, cell_height=13, row_strips=(path,))
    reference = QImage.fromData(data).convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    return path, definition, reference


def _with_exact_alpha(encoded: bytes, alphas: bytes | bytearray) -> bytes:
    # Retain Qt's encoded color, avoiding quantization of the test alpha.
    assert encoded[30:34] == b"ALPH"
    length = int.from_bytes(encoded[34:38], "little")
    color = encoded[38 + length + length % 2:]
    body = encoded[8:34] + len(alphas).to_bytes(4, "little") + alphas + bytes(len(alphas) % 2) + color
    return b"RIFF" + len(body).to_bytes(4, "little") + body


@pytest.mark.parametrize("source", ["header", "qt", "invalid"])
def test_header_scan_closes_the_checked_descriptor(monkeypatch, tmp_path, source):
    path, definition, _ = _strip(tmp_path)
    io = Mock(wraps=os, SEEK_SET=os.SEEK_SET)
    monkeypatch.setattr(atlas, "os", io)
    if source == "qt":
        monkeypatch.setattr(atlas, "_parse_webp_dimensions", lambda *_: None)
    if source == "invalid":
        path.write_bytes(b"invalid header" * 5)
        with pytest.raises(ValueError, match="could not be decoded"):
            atlas._inspect_webp_header(path, definition, "wide")
    else:
        assert atlas._inspect_webp_header(path, definition, "wide") == (51, 13, path.stat().st_size)
    fd = io.fstat.call_args.args[0]
    io.open.assert_called_once_with(path, atlas._READ_BINARY)
    io.read.assert_called_once_with(fd, 30)
    io.close.assert_called_once_with(fd)


def test_missing_library_does_not_touch_the_reader(monkeypatch):
    monkeypatch.setattr(webp, "_decode", None)
    stream = _webp()
    assert not webp.available()
    assert webp.read_strip(stream, stream.size(), 51, 13, padded=False) is None
    assert stream.pos() == 0


def test_decoder_rejection_rewinds_and_uses_qt(monkeypatch, tmp_path):
    path, definition, reference = _strip(tmp_path)
    decode = Mock(return_value=0)
    monkeypatch.setattr(webp, "_decode", decode)
    monkeypatch.setattr(atlas, "_MIB", 256)
    result = atlas._decode_webp_path_image(path, definition, "wide", (51, 13))
    assert result == reference
    decode.assert_called_once()
    _, size, _, capacity, width, height, _ = decode.call_args.args
    assert (size, capacity, width, height) == (path.stat().st_size, 51 * 13 * 4, 51, 13)


@pytest.mark.parametrize("problem", (BufferError, MemoryError))
def test_native_buffer_failure_rewinds_for_qt(monkeypatch, tmp_path, problem):
    path, definition, reference = _strip(tmp_path)
    decode = Mock(side_effect=problem)
    monkeypatch.setattr(webp, "_decode", decode)
    monkeypatch.setattr(atlas, "_MIB", 256)
    assert atlas._decode_webp_path_image(path, definition, "wide", (51, 13)) == reference
    decode.assert_called_once()


@pytest.mark.skipif(webp.image_operations is None, reason="padded Qt strip storage requires the native bridge")
def test_qt_retry_reuses_the_padding_credit(monkeypatch, tmp_path):
    path, definition, reference = _strip(tmp_path)
    monkeypatch.setattr(webp, "_decode", Mock(return_value=0))
    monkeypatch.setattr(atlas, "_MIB", 256)
    charged = []

    def reserve(amount):
        charged.append(amount)
        return True

    lease = atlas._reserved_source.set((path, path.stat().st_size, reserve))
    scaling = atlas._scaling_strip.set(True)
    try:
        result = atlas._decode_webp_path_image(path, definition, "wide", (51, 13))
    finally:
        atlas._scaling_strip.reset(scaling)
        atlas._reserved_source.reset(lease)
    assert result == reference
    assert charged == [51 * 4, 13 * 51 * 4]
    assert len(webp.image_operations.strip_bits(result)) == sum(charged)


def test_changed_source_cannot_outgrow_its_encoded_reservation(monkeypatch, tmp_path):
    path, definition, _ = _strip(tmp_path)
    decode = Mock()
    monkeypatch.setattr(webp, "_decode", decode)
    monkeypatch.setattr(atlas, "_MIB", 256)
    token = atlas._reserved_source.set((path, path.stat().st_size - 1, lambda _: True))
    try:
        with pytest.raises(ValueError, match="grew since inspection"):
            atlas._decode_webp_path_image(path, definition, "wide", (51, 13))
    finally:
        atlas._reserved_source.reset(token)
    decode.assert_not_called()


@pytest.mark.skipif(not webp.available(), reason="optional Windows x64 decoder is not built")
@pytest.mark.parametrize("padding", [False, True])
@pytest.mark.parametrize("threaded", [False, True])
def test_strip_matches_qt_including_last_stride_and_scalar_tail(monkeypatch, tmp_path, padding, threaded):
    path, definition, reference = _strip(tmp_path)
    reserve = Mock(return_value=padding)
    monkeypatch.setattr(webp, "_threaded", threaded)
    monkeypatch.setattr(atlas, "_MIB", 256)
    monkeypatch.setattr(atlas, "_atlas_dimensions", Mock(side_effect=AssertionError("unexpected Qt retry")))
    lease = atlas._reserved_source.set((path, path.stat().st_size, reserve))
    scaling = atlas._scaling_strip.set(True)
    try:
        result = atlas._decode_webp_path_image(path, definition, "wide", (51, 13))
    finally:
        atlas._scaling_strip.reset(scaling)
        atlas._reserved_source.reset(lease)
    reserve.assert_called_once_with(51 * 4)
    assert result == reference
    assert len(webp.image_operations.strip_bits(result)) == 51 * 4 * (13 + padding)
    for col in range(3):
        actual = atlas._AtlasCache.scale_strip_cell(result, definition, 0, col, 9, 7)
        expected = reference.copy(17 * col, 0, 17, 13).scaled(9, 7, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        assert actual == expected


@pytest.mark.skipif(not webp.available(), reason="optional Windows x64 decoder is not built")
@pytest.mark.parametrize(("width", "height"), [(1, 37), (62, 32), (65, 49), (1024, 57)])
@pytest.mark.parametrize("threaded", [False, True])
def test_alpha_emission_matches_qt_across_row_groups_and_preserves_guards(width, height, threaded):
    data = bytes(_webp(width, height).data())
    expected = QImage.fromData(data).convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    assert not expected.isNull()
    size = width * height * 4
    guard = b"guard"
    pixels = ctypes.create_string_buffer(guard + b"\xa5" * size + guard)
    assert webp._decode(data, len(data), ctypes.byref(pixels, len(guard)), size, width, height, threaded)
    assert pixels.raw == guard + bytes(expected.constBits()) + guard + b"\0"


@pytest.mark.skipif(not webp.available(), reason="optional Windows x64 decoder is not built")
def test_constant_alpha_runs_and_mixed_edges_preserve_every_alpha_value():
    width, height = 19, 256
    source = QImage(width, height, QImage.Format.Format_ARGB32)
    alphas = bytearray([0])  # Uncompressed ALPH, no predictor.
    for y in range(height):
        for x in range(width):
            # Each row includes a clear block, an opaque block, a uniform
            # ramp value, four different values and a three-pixel tail.
            alpha = (0, 255, y, (y + x) % 256, y)[x // 4]
            alphas.append(alpha)
            source.setPixelColor(x, y, QColor(255 - y, x * 13, y, alpha))
    stream = QBuffer()
    assert stream.open(QIODevice.OpenModeFlag.ReadWrite)
    assert source.save(stream, "WEBP", 85)
    data = _with_exact_alpha(bytes(stream.data()), alphas)
    reference = QImage.fromData(data).convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    stream.close()
    stream.setData(data)
    assert stream.open(QIODevice.OpenModeFlag.ReadOnly)
    actual = webp.read_strip(stream, len(data), width, height, padded=True)
    assert actual is not None and actual == reference
    assert [actual.pixelColor(9, y).alpha() for y in range(height)] == list(range(256))


@pytest.mark.skipif(not webp.available(), reason="optional Windows x64 decoder is not built")
@pytest.mark.parametrize("width,height", [(511, 16), (512, 1), (513, 2), (639, 17), (640, 32), (769, 47)])
@pytest.mark.parametrize("threaded", [False, True])
def test_transparent_spans_preserve_chroma_at_both_edges(width, height, threaded):
    pixels = bytearray(Random(74).randbytes(width * height * 4))
    image = QImage(pixels, width, height, width * 4, QImage.Format.Format_ARGB32)
    stream = QBuffer()
    assert stream.open(QIODevice.OpenModeFlag.WriteOnly) and image.save(stream, "WEBP", 85)
    alpha = bytearray(1 + width * height)
    for y in range(height):
        # Paired rows can have coverage on only one side. Alternate opaque
        # bands, isolated translucent pixels and entirely empty rows.
        start = 1 + y * width
        if y % 8 in (0, 3):
            for x in (0, 127, 256, 257, 383, width - 1):
                alpha[start + x] = (x + y) % 255 + 1
        elif y % 8 == 5:
            alpha[start + 128:start + 256] = b"\xff" * 128
    data = _with_exact_alpha(bytes(stream.data()), alpha)
    original = QImage.fromData(data).convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    assert not original.isNull()
    size = len(pixels)
    guard = b"guard"
    out = ctypes.create_string_buffer(guard + b"\xa5" * size + guard)
    assert webp._decode(data, len(data), ctypes.byref(out, len(guard)), size, width, height, threaded)
    assert out.raw == guard + bytes(original.constBits()) + guard + b"\0"


@pytest.mark.skipif(not webp.available(), reason="optional Windows x64 decoder is not built")
def test_wrong_dimensions_truncated_and_noncanonical_input_return_to_qt(monkeypatch, tmp_path):
    path, definition, reference = _strip(tmp_path)
    monkeypatch.setattr(atlas, "_MIB", 256)
    with pytest.raises(ValueError, match="dimensions changed"):
        atlas._decode_webp_path_image(path, definition, "wide", (34, 13))
    stream = _webp()
    for size in (1, 38, stream.size() - 1):
        assert webp.read_strip(stream, size, 51, 13, padded=False) is None
        assert stream.pos() == 0
    path.write_bytes(path.read_bytes() + b"\0\0")
    assert atlas._decode_webp_path_image(path, definition, "wide", (51, 13)) == reference


@pytest.mark.skipif(not webp.available(), reason="optional Windows x64 decoder is not built")
def test_decoder_respects_output_capacity():
    data = bytes(_webp().data())
    out = ctypes.create_string_buffer(b"untouched")
    assert not webp._decode(data, len(data), out, len(out), 51, 13, 1)
    assert out.value == b"untouched"
    assert webp.verify()


@pytest.mark.skipif(webp.image_operations is None, reason="padded Qt strip storage requires the native bridge")
@pytest.mark.parametrize("padded", [False, True])
@pytest.mark.parametrize("case", ["free", "image", "slice", "raw", "revision", "tight", "pressure", "shutdown"])
def test_transient_strip_reuse_respects_owners_and_decode_budget(monkeypatch, tmp_path, case, padded):
    from concurrent.futures import Future
    from threading import Event
    from time import monotonic
    from weakref import ref

    from shiyi_desktop_pet.render_resources import PackRevision, SharedRenderResources

    size = 51 * 4 * (13 + int(padded))
    budget = size * (7 if case == "tight" else 8)
    resources = SharedRenderResources(strip_workers=1, decode_budget_bytes=budget)
    first = resources.open_session("first", PackRevision(tmp_path / "pet.json", "uhd", "", 1))
    other = resources.open_session("other", PackRevision(tmp_path / "pet.json", "uhd", "", 2))
    start, done = Event(), Future()
    blocks, aliases = [], []

    def decode(data, count, pixels, capacity, width, height, threaded):
        assert (width, height, capacity) == (51, 13, size)
        ctypes.memset(pixels, 0 if blocks else 255, width * height * 4)
        return 1

    def read():
        stream = _webp()
        image = webp.read_strip(stream, stream.size(), 51, 13, padded=padded)
        assert image is not None
        if padded:
            assert not any(image._strip_storage[-51 * 4:])
        return image

    def work(index, session):
        try:
            assert start.wait(5)
            metrics = resources.metrics()
            assert metrics["decode_bytes"] + metrics["spare_strip_bytes"] <= budget
            with session.processing():
                image = resources.read_image(
                    session.revision, index, size, read, keep_for_composition=True, cache_raw=case == "raw",
                )
                assert image.pixel(0, 0) == (0 if index else 0xFFFFFFFF)
                blocks.append(getattr(image, "_strip_block", None))
                if not index and case == "image":
                    aliases.append(QImage(image))
                if not index and case == "slice":
                    aliases.append(image._strip_storage[4:8])
            if case == "shutdown":
                assert resources.metrics()["spare_strip_bytes"] == size
                resources.begin_shutdown()
                assert resources.metrics()["spare_strip_bytes"] == 0
            if index or case == "shutdown":
                done.set_result(None)
        except BaseException as error:
            if not done.done():
                done.set_exception(error)

    monkeypatch.setattr(webp, "_decode", decode)
    try:
        resources.schedule_strip(0, lambda: work(0, first), priority=0, amount=size)
        if case != "shutdown":
            session = other if case == "revision" else first
            cost = budget if case == "pressure" else size
            resources.schedule_strip(1, lambda: work(1, session), priority=0, amount=cost)
        start.set()
        done.result(timeout=10)
        with resources._condition:
            assert resources._condition.wait_for(lambda: not resources._strip_running, 5)
        assert resources.metrics()["spare_strip_bytes"] == resources.metrics()["decode_bytes"] == 0
        if case in ("raw", "tight"):
            assert blocks == [None, None]
        elif case != "shutdown":
            assert all(block is not None for block in blocks)
            assert (blocks[0] is blocks[1]) == (case == "free")
        if case == "free":
            released = Event()
            last = ref(blocks[-1], lambda _: released.set())
            blocks.clear()
            assert released.wait(5) and last() is None
        if case == "image":
            assert aliases[0].pixel(0, 0) == 0xFFFFFFFF
        if case == "slice":
            assert bytes(aliases[0]) == b"\xff" * 4
    finally:
        start.set()
        resources.shutdown()
        assert resources.wait_for_workers(monotonic() + 5)


@pytest.mark.skipif(webp.image_operations is None, reason="padded Qt strip storage requires the native bridge")
def test_last_strip_keeps_credit_until_storage_is_released(tmp_path):
    from concurrent.futures import Future
    from threading import Event
    from time import monotonic
    from weakref import ref

    from shiyi_desktop_pet.render_resources import PackRevision, SharedRenderResources, take_strip_buffer

    size = 4 * 4 * 4
    resources = SharedRenderResources(strip_workers=2, decode_budget_bytes=8 * size)
    revision = PackRevision(tmp_path / "pet.json", "uhd", "", 1)
    session = resources.open_session("pet", revision)
    retiring, release, next_job = Future(), Event(), Event()
    refs = []

    def on_release(_):
        retiring.set_result(resources.metrics())
        release.wait(5)

    def read():
        block = take_strip_buffer(size)
        refs.append(ref(block, on_release))
        return webp.image_operations.empty_strip(4, 3, padded=True, storage=block)

    def work():
        with session.processing():
            resources.read_image(revision, "row", size, read, keep_for_composition=True, cache_raw=False)

    try:
        resources.schedule_strip("row", work, priority=0, amount=size)
        snapshot = retiring.result(timeout=5)
        assert snapshot["active_strip_rows"] == 1
        assert snapshot["decode_bytes"] == size
        # A new request can acquire the scheduler lock but must wait for the credit.
        resources.schedule_strip("full", next_job.set, priority=0, amount=8 * size)
        assert resources.metrics()["queued_strip_rows"] == 1
        assert not next_job.is_set()
        release.set()
        assert next_job.wait(5)
    finally:
        release.set()
        resources.shutdown()
        assert resources.wait_for_workers(monotonic() + 5)
    assert resources.metrics()["spare_strip_bytes"] == resources.metrics()["decode_bytes"] == 0
