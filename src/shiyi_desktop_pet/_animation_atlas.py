"""Inspect atlas geometry and keep recently used decoded WebP images bounded."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock, RLock
import os
import stat

from PySide6.QtCore import QFile, QFileDevice, QIODevice
from PySide6.QtGui import QImage, QImageReader

from ._pet_pack_files import (
    _MAX_ATLAS_BYTES,
    _MAX_ATLAS_DIMENSION,
    _MAX_ATLAS_PIXELS,
    _MAX_ATLASES,
    _MAX_DECODED_PIXELS,
)
from .models import ActionKey, ActionRole, PetActionLayerDefinition, PetAtlasDefinition, PetDefinition


_ATLAS_CACHE_PIXELS = 250_000_000
_ATLAS_CACHE_COUNT = 2
_MIB = 1024 * 1024
_QT_DECODE_LOCK = Lock()

_AtlasInspection = tuple[dict[str, tuple[int, int]], dict[str, set[tuple[int, int]]]]


class AtlasFrameError(ValueError):
    """An atlas passed registry inspection but a frame fetch could not decode it."""

    def __init__(self, atlas_id: str, cause: OSError | ValueError) -> None:
        self.atlas_id = atlas_id
        super().__init__(str(cause))


@contextmanager
def _open_atlas_reader(atlas: PetAtlasDefinition) -> Iterator[tuple[QImageReader, int]]:
    path = atlas.path
    if path.is_symlink():
        raise ValueError(f"atlas {atlas.key} file cannot be a link")
    decode_error = f"atlas {atlas.key} could not be decoded as WebP"
    try:
        with path.open("rb", buffering=0) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"atlas {atlas.key} is not a regular file")
            size = info.st_size
            if size > _MAX_ATLAS_BYTES:
                raise ValueError(f"encoded atlas files may total at most {_MAX_ATLAS_BYTES // _MIB} MiB")

            header = source.read(12)
            if (
                len(header) != 12
                or header[:4] != b"RIFF"
                or header[8:12] != b"WEBP"
                or not 20 <= int.from_bytes(header[4:8], "little") + 8 <= size
            ):
                raise ValueError(decode_error)

            first_chunk = source.read(9)
            if (
                len(first_chunk) == 9
                and first_chunk[:4] == b"VP8X"
                and first_chunk[8] & 0x02
            ):
                raise ValueError(f"atlas {atlas.key} must be a still WebP image")

            source.seek(0)
            device = QFile()
            if not device.open(
                source.fileno(),
                QIODevice.OpenModeFlag.ReadOnly,
                QFileDevice.FileHandleFlag.DontCloseHandle,
            ):
                raise OSError(f"cannot access atlas {path}: {device.errorString()}")
            try:
                reader = QImageReader(device, b"webp")
                reader.setAutoDetectImageFormat(False)
                try:
                    yield reader, size
                finally:
                    if device.error() != QFileDevice.FileError.NoError:
                        raise OSError(f"cannot read atlas {path}: {device.errorString()}")
            finally:
                device.close()
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError) as error:
        raise ValueError(f"atlas {atlas.key} file is missing") from error


def _atlas_dimensions(
    atlas: PetAtlasDefinition, reader: QImageReader
) -> tuple[int, int]:
    size = reader.size()
    width, height = size.width(), size.height()
    if width <= 0 or height <= 0:
        raise ValueError(f"atlas {atlas.key} could not be decoded as WebP")
    if max(width, height) > _MAX_ATLAS_DIMENSION:
        raise ValueError(f"atlas {atlas.key} may be at most {_MAX_ATLAS_DIMENSION:,} pixels per side")
    if width * height > _MAX_ATLAS_PIXELS:
        raise ValueError(f"atlas {atlas.key} may contain at most {_MAX_ATLAS_PIXELS:,} decoded pixels")
    if width % atlas.cell_width or height % atlas.cell_height:
        raise ValueError(f"atlas {atlas.key} dimensions must be cell-size multiples")
    return width, height


def _overlay_only_action(definition: PetDefinition) -> ActionKey | None:
    effect = definition.form_transition_effect
    if effect is None:
        return None
    key = effect.action
    if any(
        (action.action_id == key and action.role is not ActionRole.INTERACTION)
        or key in (action.takeoff_action, action.land_action)
        for action in definition.actions
    ):
        return None
    if any(
        key in (
            form.idle_action,
            form.gaze_action,
            form.move_right_action,
            form.move_left_action,
            form.burst_right_action,
            form.burst_left_action,
            form.representative_action,
            *form.interaction_actions,
        )
        for form in definition.forms
    ):
        return None
    if any(
        key in (
            item.enter_action,
            item.exit_action,
            *(choice.action_id for choice in item.resident_actions),
        )
        for item in definition.transformations
    ):
        return None
    if any(step.action_id == key for sequence in definition.sequences for step in sequence.steps):
        return None
    if any(action == key for _, action in definition.digit_shortcuts):
        return None
    return key


def _inspect_atlases(
    definition: PetDefinition, icon_atlas: str
) -> _AtlasInspection:
    if not 1 <= len(definition.atlases) <= _MAX_ATLASES:
        raise ValueError(f"v4 atlases must contain 1 through {_MAX_ATLASES} named atlases")
    dimensions: dict[str, tuple[int, int]] = {}
    encoded_bytes = decoded_pixels = 0
    for atlas in definition.atlases:
        with _open_atlas_reader(atlas) as (reader, size):
            width, height = _atlas_dimensions(atlas, reader)
        encoded_bytes += size
        decoded_pixels += width * height
        if encoded_bytes > _MAX_ATLAS_BYTES:
            raise ValueError(f"encoded atlas files may total at most {_MAX_ATLAS_BYTES // _MIB} MiB")
        if decoded_pixels > _MAX_DECODED_PIXELS:
            raise ValueError(f"atlases may contain at most {_MAX_DECODED_PIXELS:,} decoded pixels")
        dimensions[atlas.key] = width, height

    atlas_map = {atlas.key: atlas for atlas in definition.atlases}
    if icon_atlas not in atlas_map:
        raise ValueError("iconFrame references an unknown atlas")
    icon_row, icon_column = definition.icon_frame
    width, height = dimensions[icon_atlas]
    icon = atlas_map[icon_atlas]
    if not (
        0 <= icon_row < height // icon.cell_height
        and 0 <= icon_column < width // icon.cell_width
    ):
        raise ValueError("iconFrame is outside the atlas")

    overlay_only_action = _overlay_only_action(definition)
    body_cells: dict[str, set[tuple[int, int]]] = {key: set() for key in atlas_map}
    for action in definition.actions:
        if action.spec is None:
            raise ValueError(f"action {action.key} has no animation timing")
        for layer in action.layers:
            if layer.atlas_id not in atlas_map:
                raise ValueError(f"actions.{action.key}.layers references an unknown atlas")
            atlas = atlas_map[layer.atlas_id]
            indices = layer.frame_map if layer.frame_map is not None else range(action.spec.frame_count)
            for index in indices:
                if index is None:
                    continue
                coordinate = _cell_coordinates(atlas, dimensions[atlas.key], layer, index)
                # A pure transition effect can start or end on transparent frames.
                if layer.hit_test and action.action_id != overlay_only_action:
                    body_cells[atlas.key].add(coordinate)
    return dimensions, body_cells


def _decode_atlas_image(atlas: PetAtlasDefinition, dimensions: tuple[int, int]) -> QImage:
    with _open_atlas_reader(atlas) as (reader, _):
        if _atlas_dimensions(atlas, reader) != dimensions:
            raise ValueError(f"atlas {atlas.key} dimensions changed since loading the pack")
        width, height = dimensions
        required_mib = (width * height * 4 + _MIB - 1) // _MIB
        # Qt's default is 256 MiB. Only raise it for this already checked WebP.
        with _QT_DECODE_LOCK:
            previous_limit = QImageReader.allocationLimit()
            expand = 0 < previous_limit < required_mib
            if expand:
                QImageReader.setAllocationLimit(required_mib)
            try:
                image = reader.read()
            finally:
                if expand:
                    QImageReader.setAllocationLimit(previous_limit)
    if image.isNull():
        raise ValueError(f"atlas {atlas.key} could not be decoded as WebP")
    if (image.width(), image.height()) != dimensions:
        raise ValueError(f"atlas {atlas.key} decoded dimensions do not match its header")
    if not image.hasAlphaChannel():
        raise ValueError(f"atlas {atlas.key} must have alpha")
    return _to_rgba8888(image)


def _to_rgba8888(image: QImage) -> QImage:
    if image.format() != QImage.Format.Format_RGBA8888:
        image.convertTo(QImage.Format.Format_RGBA8888)
    return image


def _has_visible_pixel(
    alpha: memoryview, stride: int, atlas: PetAtlasDefinition, row: int, column: int
) -> bool:
    width = atlas.cell_width
    empty_scanline = bytes(width)
    first = row * atlas.cell_height * stride + column * width
    for start in range(first, first + atlas.cell_height * stride, stride):
        if alpha[start:start + width].tobytes() != empty_scanline:
            return True
    return False


def _frame_angles(frame_count: int) -> tuple[float, ...]:
    if frame_count == 0:
        return ()
    step = 360.0 / frame_count
    return tuple(index * step for index in range(frame_count))


def _cell_coordinates(
    atlas: PetAtlasDefinition,
    dimensions: tuple[int, int],
    layer: PetActionLayerDefinition,
    local_index: int,
) -> tuple[int, int]:
    width, height = dimensions
    columns = width // atlas.cell_width
    start = layer.row * columns + layer.start_column
    row, column = divmod(start + local_index, columns)
    if row >= height // atlas.cell_height:
        raise ValueError(
            f"action layer references an unavailable {layer.atlas_id} atlas cell"
        )
    return row, column


def _cell(
    image: QImage, atlas: PetAtlasDefinition, row: int, column: int
) -> QImage:
    return image.copy(
        column * atlas.cell_width,
        row * atlas.cell_height,
        atlas.cell_width,
        atlas.cell_height,
    )


class _AtlasCache:
    """Cache decoded atlases by pixel count. Returned cells own their pixels."""

    def __init__(
        self, definition: PetDefinition, icon_atlas: str, *,
        inspected_atlases: _AtlasInspection | None = None,
    ) -> None:
        self.definitions = {atlas.key: atlas for atlas in definition.atlases}
        if inspected_atlases is None:
            inspected_atlases = _inspect_atlases(definition, icon_atlas)
        self.dimensions, self._body_cells = inspected_atlases
        self._icon_atlas = icon_atlas
        self._icon_frame = definition.icon_frame
        self._images: OrderedDict[str, QImage] = OrderedDict()
        self._pixel_count = 0
        self._lock = RLock()

    def _pixel_size(self, key: str) -> int:
        width, height = self.dimensions[key]
        return width * height

    def pixel_size(self, key: str) -> int:
        return self._pixel_size(key)

    def is_resident(self, key: str) -> bool:
        with self._lock:
            return key in self._images

    def preload(self, key: str) -> None:
        """Decode and validate *key* into the LRU cache safely from a worker thread."""
        with self._lock:
            if key in self._images:
                self._images.move_to_end(key)
                return
        # Decode outside the cache lock so GUI cache lookups never stall on WebP decoding!
        image = self._read(key)
        pixels = self._pixel_size(key)
        with self._lock:
            if key in self._images:
                self._images.move_to_end(key)
                return
            while self._images and (
                len(self._images) >= _ATLAS_CACHE_COUNT
                or self._pixel_count + pixels > _ATLAS_CACHE_PIXELS
            ):
                oldest = next(iter(self._images))
                del self._images[oldest]
                self._pixel_count -= self._pixel_size(oldest)
            if pixels <= _ATLAS_CACHE_PIXELS:
                self._images[key] = image
                self._pixel_count += pixels

    def _read(self, key: str) -> QImage:
        atlas = self.definitions[key]
        image = _decode_atlas_image(atlas, self.dimensions[key])
        cells = self._body_cells[key]
        is_icon = key == self._icon_atlas
        if not is_icon and not cells:
            return image

        alpha_image = image.convertToFormat(QImage.Format.Format_Alpha8)
        if alpha_image.isNull():
            raise ValueError(f"atlas {key} could not allocate its alpha channel")
        alpha = alpha_image.constBits()
        stride = alpha_image.bytesPerLine()
        if is_icon and not _has_visible_pixel(alpha, stride, atlas, *self._icon_frame):
            raise ValueError("iconFrame must select a visible atlas cell")
        for row, column in cells:
            if not _has_visible_pixel(alpha, stride, atlas, row, column):
                raise ValueError(
                    f"atlas {key} body cell at row {row} column {column} is empty"
                )
        return image

    def can_keep(self, keys: set[str]) -> bool:
        return (
            len(keys) <= _ATLAS_CACHE_COUNT
            and sum(self._pixel_size(key) for key in keys) <= _ATLAS_CACHE_PIXELS
        )

    def _image(self, key: str) -> QImage:
        with self._lock:
            image = self._images.get(key)
            if image is not None:
                self._images.move_to_end(key)
                return image
            pixels = self._pixel_size(key)
            while self._images and (
                len(self._images) >= _ATLAS_CACHE_COUNT
                or self._pixel_count + pixels > _ATLAS_CACHE_PIXELS
            ):
                oldest = next(iter(self._images))
                del self._images[oldest]
                self._pixel_count -= self._pixel_size(oldest)
            image = self._read(key)
            if pixels <= _ATLAS_CACHE_PIXELS:
                self._images[key] = image
                self._pixel_count += pixels
            return image

    def icon(self) -> QImage:
        key = self._icon_atlas
        return _cell(self._image(key), self.definitions[key], *self._icon_frame)

    def _frame_image(self, key: str) -> QImage:
        try:
            return self._image(key)
        except (OSError, ValueError) as error:
            raise AtlasFrameError(key, error) from error

    def cell(self, key: str, row: int, column: int) -> QImage:
        return _cell(self._frame_image(key), self.definitions[key], row, column)

    def copy_cells(
        self, requested: dict[str, set[tuple[int, int]]]
    ) -> dict[str, dict[tuple[int, int], QImage]]:
        # Consume resident atlases before loading ones that could evict them.
        with self._lock:
            ordered_keys = sorted(requested, key=lambda key: key not in self._images)
        cells = {}
        for key in ordered_keys:
            image = self._frame_image(key)
            atlas = self.definitions[key]
            cells[key] = {
                (row, column): _cell(image, atlas, row, column)
                for row, column in requested[key]
            }
            del image
        return cells

    def clear(self) -> None:
        with self._lock:
            self._images.clear()
            self._pixel_count = 0

    def validate(self) -> None:
        self.clear()
        for key in self.definitions:
            self._read(key)
