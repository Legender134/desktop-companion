"""Inspect atlas geometry and keep recently used decoded WebP images bounded."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import Future
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Lock, RLock
from typing import NamedTuple
import os
import stat
import sys

from PySide6.QtCore import QFile, QFileDevice, QIODevice, Qt
from PySide6.QtGui import QImage, QImageReader

from . import _webp_decoder
from ._pet_pack_files import (
    _MAX_ATLAS_BYTES,
    _MAX_ATLAS_DIMENSION,
    _MAX_ATLAS_PIXELS,
    _MAX_ATLASES,
    _MAX_DECODED_PIXELS,
    _MAX_ROW_STRIPS,
    _check_atlas_file_size,
    _stat_regular_atlas_file,
)
from .models import ActionKey, ActionRole, PetActionLayerDefinition, PetAtlasDefinition, PetDefinition
from ._qt_image_workers import image_operations
from .render_resources import PackRevision, SharedRenderResources


_ATLAS_CACHE_PIXELS = 256_000_000
_ATLAS_CACHE_COUNT = 2
_STRIP_CACHE_COUNT = 32
_MIB = 1024 * 1024
_QT_DECODE_LOCK = Lock()
_QT_LIMIT_STATE: tuple[int | None, int] = (None, 0)


class _AtlasInspection(NamedTuple):
    dimensions: dict[str, tuple[int, int]]
    body_cells: dict[str, set[tuple[int, int]]]
    encoded_bytes: dict[Path, int]
    revision: PackRevision


_reserved_source: ContextVar[tuple[Path, int, Callable[[int], bool]] | None] = ContextVar(
    "reserved_atlas_source", default=None,
)


class AtlasCacheMiss(Exception):
    """The GUI can use resident pixels, but must defer this read to a worker."""


_cache_only = ContextVar("atlas_cache_only", default=False)


@contextmanager
def cached_atlas_reads() -> Iterator[None]:
    """Guard even a concurrent eviction between a residency check and composition."""
    token = _cache_only.set(True)
    try:
        yield
    finally:
        _cache_only.reset(token)
_scaling_strip: ContextVar[bool] = ContextVar("scaling_atlas_strip", default=False)


class AtlasFrameError(ValueError):
    """An atlas passed registry inspection but a frame fetch could not decode it."""

    def __init__(self, atlas_id: str, cause: OSError | ValueError) -> None:
        self.atlas_id = atlas_id
        super().__init__(str(cause))


@contextmanager
def _open_webp_path_reader(path: Path, label: str) -> Iterator[tuple[QImageReader, int]]:
    if path.is_symlink():
        raise ValueError(f"atlas {label} file cannot be a link")
    decode_error = f"atlas {label} could not be decoded as WebP"
    try:
        with path.open("rb", buffering=0) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"atlas {label} is not a regular file")
            size = info.st_size
            _check_atlas_file_size(size, label)
            reservation = _reserved_source.get()
            if reservation is not None and reservation[0] == path and size > reservation[1]:
                raise ValueError(f"atlas {label} grew since inspection; reload the pack")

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
                raise ValueError(f"atlas {label} must be a still WebP image")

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
        raise ValueError(f"atlas {label} file is missing") from error


@contextmanager
def _open_atlas_reader(atlas: PetAtlasDefinition) -> Iterator[tuple[QImageReader, int]]:
    with _open_webp_path_reader(atlas.path, atlas.key) as result:
        yield result


def _check_atlas_dimensions(
    atlas: PetAtlasDefinition, width: int, height: int
) -> tuple[int, int]:
    if width <= 0 or height <= 0:
        raise ValueError(f"atlas {atlas.key} could not be decoded as WebP")
    if max(width, height) > _MAX_ATLAS_DIMENSION:
        raise ValueError(f"atlas {atlas.key} may be at most {_MAX_ATLAS_DIMENSION:,} pixels per side")
    if width * height > _MAX_ATLAS_PIXELS:
        raise ValueError(f"atlas {atlas.key} may contain at most {_MAX_ATLAS_PIXELS:,} decoded pixels")
    if width % atlas.cell_width or height % atlas.cell_height:
        raise ValueError(f"atlas {atlas.key} dimensions must be cell-size multiples")
    return width, height


def _atlas_dimensions(
    atlas: PetAtlasDefinition, reader: QImageReader
) -> tuple[int, int]:
    size = reader.size()
    return _check_atlas_dimensions(atlas, size.width(), size.height())


def _parse_webp_dimensions(data: bytes, label: str) -> tuple[int, int] | None:
    """Parse still-WebP dimensions from the first 30 bytes without instantiating Qt."""
    if len(data) < 20:
        return None
    chunk_id = data[12:16]
    chunk_size = int.from_bytes(data[16:20], "little")
    if chunk_id == b"VP8X":
        if len(data) >= 21 and (data[20] & 0x02):
            raise ValueError(f"atlas {label} must be a still WebP image")
        if len(data) < 30 or chunk_size < 10:
            return None
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        return width, height
    if chunk_id == b"VP8L":
        if len(data) < 25 or chunk_size < 5 or data[20] != 0x2F:
            return None
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if chunk_id == b"VP8 ":
        if len(data) < 30 or chunk_size < 10:
            return None
        if (data[20] & 0x01) != 0 or data[23:26] != b"\x9d\x01\x2a":
            return None
        width = int.from_bytes(data[26:28], "little") & 0x3FFF
        height = int.from_bytes(data[28:30], "little") & 0x3FFF
        return width, height
    return None


_READ_BINARY = os.O_RDONLY | getattr(os, "O_BINARY", 0)


def _inspect_webp_header(
    path: Path, atlas: PetAtlasDefinition, label: str
) -> tuple[int, int, int]:
    """Validate security/still-WebP invariants and read (width, height, size) quickly."""
    decode_error = f"atlas {label} could not be decoded as WebP"
    try:
        linfo = os.lstat(path)
        if stat.S_ISLNK(linfo.st_mode):
            raise ValueError(f"atlas {label} file cannot be a link")
        if not stat.S_ISREG(linfo.st_mode):
            raise ValueError(f"atlas {label} is not a regular file")
        _check_atlas_file_size(linfo.st_size, label)

        # A scan can touch thousands of strips. FileIO would query metadata
        # again when constructing a wrapper for this one 30-byte read.
        fd = os.open(path, _READ_BINARY)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"atlas {label} is not a regular file")
            size = info.st_size
            _check_atlas_file_size(size, label)

            header = os.read(fd, 30)
            if (
                len(header) < 20
                or header[:4] != b"RIFF"
                or header[8:12] != b"WEBP"
                or not 20 <= int.from_bytes(header[4:8], "little") + 8 <= size
            ):
                raise ValueError(decode_error)

            parsed = _parse_webp_dimensions(header, label)
            if parsed is not None:
                width, height = _check_atlas_dimensions(atlas, *parsed)
                return width, height, size

            # Unknown or uncommon chunk layout: fall back to Qt's WebP header reader.
            os.lseek(fd, 0, os.SEEK_SET)
            device = QFile()
            if not device.open(
                fd,
                QIODevice.OpenModeFlag.ReadOnly,
                QFileDevice.FileHandleFlag.DontCloseHandle,
            ):
                raise OSError(f"cannot access atlas {path}: {device.errorString()}")
            try:
                reader = QImageReader(device, b"webp")
                reader.setAutoDetectImageFormat(False)
                width, height = _atlas_dimensions(atlas, reader)
                if device.error() != QFileDevice.FileError.NoError:
                    raise OSError(f"cannot read atlas {path}: {device.errorString()}")
            finally:
                device.close()
            return width, height, size
        finally:
            os.close(fd)
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError) as error:
        raise ValueError(f"atlas {label} file is missing") from error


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


def _inspect_atlas_headers(
    atlases: tuple[PetAtlasDefinition, ...],
    encoded_sizes: dict[Path, int] | None = None,
    *,
    base: _AtlasInspection | None = None,
) -> dict[str, tuple[int, int]]:
    if not 1 <= len(atlases) <= _MAX_ATLASES:
        raise ValueError(f"v4 atlases must contain 1 through {_MAX_ATLASES} named atlases")
    dimensions: dict[str, tuple[int, int]] = {}
    encoded_bytes = decoded_pixels = 0
    video_files: set[Path] = set()
    for atlas in atlases:
        if base is not None and atlas.key in base.dimensions:
            width, height = base.dimensions[atlas.key]
            decoded_pixels += width * height
            for path in atlas.row_strips or (atlas.path,):
                size = base.encoded_bytes[path]
                encoded_bytes += size
                if encoded_sizes is not None:
                    encoded_sizes[path] = size
        elif atlas.row_strips:
            if len(atlas.row_strips) > _MAX_ROW_STRIPS:
                raise ValueError(f"atlas {atlas.key} exceeds {_MAX_ROW_STRIPS} row strips")
            strip_width: int | None = None
            for row_idx, strip_path in enumerate(atlas.row_strips):
                sw, sh, size = _inspect_webp_header(strip_path, atlas, f"{atlas.key}[row {row_idx}]")
                if sh != atlas.cell_height:
                    raise ValueError(
                        f"atlas {atlas.key} row strip {row_idx} height {sh} must equal cellHeight {atlas.cell_height}"
                    )
                if strip_width is None:
                    strip_width = sw
                elif sw != strip_width:
                    raise ValueError(
                        f"atlas {atlas.key} row strip {row_idx} width {sw} does not match {strip_width}"
                    )
                encoded_bytes += size
                if encoded_sizes is not None:
                    encoded_sizes[strip_path] = size
                decoded_pixels += sw * sh
            assert strip_width is not None
            width = strip_width
            height = atlas.cell_height * len(atlas.row_strips)
        else:
            width, height, size = _inspect_webp_header(atlas.path, atlas, atlas.key)
            encoded_bytes += size
            if encoded_sizes is not None:
                encoded_sizes[atlas.path] = size
            decoded_pixels += width * height
        if atlas.video is not None:
            # Reapply the byte budget across the merged base, HD/UHD and addon atlases.
            for path in (atlas.video.path, atlas.video.hitmask_path):
                if path is None or path in video_files:
                    continue
                video_files.add(path)
                size = _stat_regular_atlas_file(
                    path, f"atlas {atlas.key} video asset is missing", f"atlas {atlas.key} video asset cannot be a link",
                )
                encoded_bytes += size
                if encoded_sizes is not None:
                    encoded_sizes[path] = size
        if encoded_bytes > _MAX_ATLAS_BYTES:
            raise ValueError(f"encoded atlas files may total at most {_MAX_ATLAS_BYTES // _MIB} MiB")
        if decoded_pixels > _MAX_DECODED_PIXELS:
            raise ValueError(f"atlases may contain at most {_MAX_DECODED_PIXELS:,} decoded pixels")
        dimensions[atlas.key] = width, height
    return dimensions


def _inspect_atlases(
    definition: PetDefinition, icon_atlas: str, *,
    previous: tuple[PetDefinition, _AtlasInspection] | None = None,
) -> _AtlasInspection:
    encoded_sizes: dict[Path, int] = {}
    base = None
    if previous is not None:
        source, inspection = previous
        # Only an unchanged prefix from this scan may skip header decoding.
        # Re-check every action and aggregate resource limit against the merge.
        if (definition.atlases[:len(source.atlases)] == source.atlases
                and inspection.revision.sources_match()):
            base = inspection
    dimensions = _inspect_atlas_headers(definition.atlases, encoded_sizes, base=base)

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
    return _AtlasInspection(dimensions, body_cells, encoded_sizes, PackRevision.from_definition(definition))


def _strip_scratch_bytes(atlas: PetAtlasDefinition, width: int) -> int:
    """Peak extra allocation while WebP pixels and the premultiplied strip overlap."""
    if (image_operations is not None and atlas.row_strips and width > atlas.cell_width
            and width * atlas.cell_height * 4 >= 8 * _MIB):
        return width * (atlas.cell_height + 1) * 4
    return 0


def _decode_webp_path_image(
    path: Path, atlas: PetAtlasDefinition, label: str, dimensions: tuple[int, int]
) -> QImage:
    global _QT_LIMIT_STATE
    reserved_padding = 0
    reservation = _reserved_source.get()
    with _open_webp_path_reader(path, label) as (reader, encoded_size):
        width, height = dimensions
        required_mib = (width * height * 4 + _MIB - 1) // _MIB
        # A concurrent oversized read may temporarily raise Qt's process-wide
        # limit. Only use the fast path for that read's original limit.
        while True:
            limit_state = _QT_LIMIT_STATE
            current_limit = QImageReader.allocationLimit()
            if limit_state is _QT_LIMIT_STATE:
                break
        if limit_state[0] is not None:
            current_limit = limit_state[0]
        fits = current_limit == 0 or required_mib <= current_limit
        if (fits and width * height * 4 >= 8 * _MIB and encoded_size >= 46
                and _webp_decoder.available() and atlas.row_strips and height == atlas.cell_height):
            _check_atlas_dimensions(atlas, width, height)
            # Decode straight into premultiplied storage. Only the extra
            # trailing stride needs a credit beyond the existing pixel budget.
            if (_scaling_strip.get() and width > atlas.cell_width
                    and (reservation is None or reservation[2](width * 4))):
                reserved_padding = width * 4
            direct = _webp_decoder.read_strip(
                reader.device(), encoded_size, width, height, padded=bool(reserved_padding),
            )
            if direct is not None:
                return direct
        if _atlas_dimensions(atlas, reader) != dimensions:
            raise ValueError(f"atlas {label} dimensions changed since loading the pack")
        if fits:
            image = reader.read()
        else:
            # Qt's limit is process-wide. Serialize only the temporary expansion.
            with _QT_DECODE_LOCK:
                previous_limit = QImageReader.allocationLimit()
                expand = 0 < previous_limit < required_mib
                if expand:
                    _QT_LIMIT_STATE = (previous_limit, _QT_LIMIT_STATE[1] + 1)
                try:
                    if expand:
                        QImageReader.setAllocationLimit(required_mib)
                    image = reader.read()
                finally:
                    if expand:
                        QImageReader.setAllocationLimit(previous_limit)
                        _QT_LIMIT_STATE = (None, _QT_LIMIT_STATE[1] + 1)
    if image.isNull():
        raise ValueError(f"atlas {label} could not be decoded as WebP")
    if (image.width(), image.height()) != dimensions:
        raise ValueError(f"atlas {label} decoded dimensions do not match its header")
    if not image.hasAlphaChannel():
        raise ValueError(f"atlas {label} must have alpha")
    # A rejected native read already charged the trailing stride until this
    # read completes. Reuse those bytes if Qt needs the larger conversion buffer.
    if (_scaling_strip.get() and height == atlas.cell_height
            and (scratch := _strip_scratch_bytes(atlas, width))
            and (reservation is None or reservation[2](scratch - reserved_padding))):
        padded = image_operations.padded_strip(image)
        if padded is not None:
            return padded
    if image.format() != QImage.Format.Format_ARGB32_Premultiplied:
        if image_operations is not None and image.sizeInBytes() >= 8 * _MIB:
            image_operations.premultiply(image)
        else:
            image.convertTo(QImage.Format.Format_ARGB32_Premultiplied)
        if image.isNull():
            raise ValueError(f"atlas {label} could not be premultiplied")
    return image


def _decode_atlas_image(atlas: PetAtlasDefinition, dimensions: tuple[int, int]) -> QImage:
    return _decode_webp_path_image(atlas.path, atlas, atlas.key, dimensions)


def _has_visible_pixel(
    alpha: memoryview,
    stride: int,
    atlas: PetAtlasDefinition,
    row: int,
    column: int,
    bpp: int = 1,
    alpha_offset: int = 0,
) -> bool:
    width = atlas.cell_width
    height = atlas.cell_height
    row_bytes = width * bpp
    first = row * height * stride + column * row_bytes
    mid = first + (height // 2) * stride
    # Probe the centre and a sparse grid before allocating/copying scanlines.
    # Thin silhouettes and isolated nonzero alpha still get a full scan.
    if alpha[mid + (width // 2) * bpp + alpha_offset]:
        return True
    if width >= 64 and height >= 64:
        for y in (4, 2, 6, 1, 3, 5, 7):
            start = first + (height * y // 8) * stride + alpha_offset
            if any(alpha[start:start + row_bytes:bpp * max(1, width // 32)]):
                return True
    empty_scanline = bytes(width)
    if bpp == 1:
        if alpha[mid:mid + width].tobytes() != empty_scanline:
            return True
        for start in range(first, first + height * stride, stride):
            if start != mid and alpha[start:start + width].tobytes() != empty_scanline:
                return True
        return False
    if alpha[mid + alpha_offset:mid + row_bytes:bpp].tobytes() != empty_scanline:
        return True
    for start in range(first, first + height * stride, stride):
        if start != mid and alpha[start + alpha_offset:start + row_bytes:bpp].tobytes() != empty_scanline:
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
        self.dimensions, self._body_cells = inspected_atlases[:2]
        # Older callers can supply just geometry and required body cells.
        self._encoded_sizes = getattr(inspected_atlases, "encoded_bytes", {})
        self.source_revision = getattr(inspected_atlases, "revision", None)
        self._icon_atlas = icon_atlas
        self._icon_frame = definition.icon_frame
        self._local_images: OrderedDict[str | tuple[str, int], QImage] = OrderedDict()
        self._shared_full_keys: OrderedDict[str, None] = OrderedDict()
        self._pixel_count = 0
        self._inflight: dict[str | tuple[str, int], Future[QImage]] = {}
        self._verified_rows: dict[tuple[str, int], tuple[Path, int, int]] = {}
        self._generation = 0
        self._lock = RLock()
        self._shared: tuple[SharedRenderResources, PackRevision] | None = None

    @property
    def _images(self) -> OrderedDict[str | tuple[str, int], QImage]:
        with self._lock:
            shared = self._shared
            if shared is None:
                return self._local_images
            keys = tuple(self._shared_full_keys)
        resources, revision = shared
        return OrderedDict((key, image) for key in keys if (image := resources.raw_image(revision, key)) is not None)

    def bind_render_resources(
        self, resources: SharedRenderResources, revision: PackRevision, *, seed_initial: bool = False,
    ) -> None:
        shared = resources, revision
        if self._shared != shared:
            if self._shared is None and seed_initial:
                with self._lock:
                    initial = tuple(self._local_images.items())
                for key, image in initial:
                    resources.seed_raw_image(revision, key, image)
            self.clear()
            self._shared = shared

    def _shared_scope(self) -> tuple[SharedRenderResources, PackRevision] | None:
        shared = self._shared
        session = SharedRenderResources.current_session()
        if (shared is not None and session is not None and session.resources is shared[0]
                and session.revision.source == shared[1].source
                and session.revision.tier == shared[1].tier):
            return shared[0], session.revision
        return shared

    def _pixel_size(self, key: str) -> int:
        width, height = self.dimensions[key]
        return width * height

    def strip_pixel_size(self, key: str) -> int:
        atlas = self.definitions[key]
        return self.dimensions[key][0] * atlas.cell_height

    def pixel_size(self, key: str) -> int:
        return self._pixel_size(key)

    def _encoded_size(self, path: Path) -> int:
        if path in self._encoded_sizes:
            return self._encoded_sizes[path]
        size = path.stat().st_size
        _check_atlas_file_size(size, path.name)
        return size

    def strip_decode_bytes(self, key: str, row: int | None, *, scaled: bool = False) -> int:
        atlas = self.definitions[key]
        encoded = (self._encoded_size(atlas.row_strips[row]) if row is not None
                   else max(self._encoded_size(path) for path in atlas.row_strips))
        size = self.strip_pixel_size(key) * 4 + encoded
        # Shared workers acquire only the extra storage needed by the chosen path.
        # Standalone admission has no shared ledger and must reserve the peak.
        if scaled and self._shared is None:
            size += _strip_scratch_bytes(atlas, self.dimensions[key][0])
        return size

    def refresh_source_revision(self, definition: PetDefinition) -> PackRevision:
        inspected = _inspect_atlases(definition, self._icon_atlas)
        if inspected.dimensions != self.dimensions:
            raise ValueError("atlas geometry changed; load a new catalog")
        self._encoded_sizes = inspected.encoded_bytes
        self.source_revision = inspected.revision
        return inspected.revision

    def has_row_strips(self, key: str) -> bool:
        return bool(self.definitions[key].row_strips)

    def is_resident(self, key: str) -> bool:
        if (shared := self._shared_scope()) is not None:
            resources, revision = shared
            return resources.raw_image_cached(revision, key)
        with self._lock:
            return key in self._local_images

    def is_cell_resident(self, key: str, row: int) -> bool:
        if (shared := self._shared_scope()) is not None:
            resources, revision = shared
            return resources.raw_image_cached(revision, (key, row) if self.definitions[key].row_strips else key)
        with self._lock:
            if self.definitions[key].row_strips:
                return (key, row) in self._local_images
            return key in self._local_images

    def row_pending(self, key: str, row: int) -> bool:
        if (shared := self._shared_scope()) is not None:
            resources, revision = shared
            return resources.raw_image_pending(revision, (key, row))
        with self._lock:
            return (key, row) in self._inflight

    def _read_strip(self, key: str, row: int) -> QImage:
        atlas = self.definitions[key]
        if not 0 <= row < len(atlas.row_strips):
            raise ValueError(f"atlas {key} row {row} is outside rowStrips")
        strip_dims = (self.dimensions[key][0], atlas.cell_height)
        path = atlas.row_strips[row]
        try:
            stat_result = os.lstat(path)
            stamp: tuple[Path, int, int] | None = (path, stat_result.st_mtime_ns, stat_result.st_size)
        except OSError:
            stamp = None
        image = _decode_webp_path_image(
            path, atlas, f"{key}[row {row}]", strip_dims
        )
        if stamp is not None:
            with self._lock:
                if self._verified_rows.get((key, row)) == stamp:
                    return image
        row_cells = [col for r, col in self._body_cells[key] if r == row]
        is_icon_row = key == self._icon_atlas and self._icon_frame[0] == row
        if not is_icon_row and not row_cells:
            return image
        alpha = image.constBits()
        stride = image.bytesPerLine()
        alpha_offset = 3 if sys.byteorder == "little" else 0
        if is_icon_row and not _has_visible_pixel(
            alpha, stride, atlas, 0, self._icon_frame[1], 4, alpha_offset
        ):
            raise ValueError("iconFrame must select a visible atlas cell")
        for col in row_cells:
            if not _has_visible_pixel(
                alpha, stride, atlas, 0, col, 4, alpha_offset
            ):
                raise ValueError(
                    f"atlas {key} body cell at row {row} column {col} is empty"
                )
        if stamp is not None:
            with self._lock:
                self._verified_rows[key, row] = stamp
        return image

    def preload_row(self, key: str, row: int) -> None:
        """Decode and cache a single row strip (or full atlas if unsharded) off the GUI thread."""
        self._get_image(key, row if self.definitions[key].row_strips else None)

    def _strip_image(self, key: str, row: int, *, keep_for_composition: bool = False,
                    cache_raw: bool = True) -> QImage:
        try:
            return self._get_image(key, row, keep_for_composition=keep_for_composition, cache_raw=cache_raw)
        except AtlasFrameError:
            raise
        except (OSError, ValueError) as error:
            raise AtlasFrameError(key, error) from error

    def preload(self, key: str) -> None:
        self._get_image(key)

    def _cache_image_locked(
        self, cache_key: str | tuple[str, int], image: QImage, victims: list[QImage], *,
        is_full_atlas: bool, generation: int,
    ) -> None:
        pixels = image.width() * image.height()
        if (
            pixels > _ATLAS_CACHE_PIXELS
            or generation != self._generation
            or cache_key in self._local_images
        ):
            return
        same_kind = [k for k in self._local_images if isinstance(k, str) == is_full_atlas]
        limit = _ATLAS_CACHE_COUNT if is_full_atlas else _STRIP_CACHE_COUNT
        if len(same_kind) >= limit:
            oldest = self._local_images.pop(same_kind[0])
            victims.append(oldest)
            self._pixel_count -= oldest.width() * oldest.height()
        while self._pixel_count + pixels > _ATLAS_CACHE_PIXELS:
            _, oldest = self._local_images.popitem(last=False)
            victims.append(oldest)
            self._pixel_count -= oldest.width() * oldest.height()
        self._local_images[cache_key] = image
        self._pixel_count += pixels

    def _get_image(self, key: str, row: int | None = None, *, keep_for_composition: bool = False,
                   cache_raw: bool = True) -> QImage:
        cache_key = key if row is None else (key, row)
        if (shared := self._shared_scope()) is not None:
            resources, revision = shared
            if _cache_only.get():
                image = resources.raw_image(revision, cache_key)
                if image is None:
                    raise AtlasCacheMiss
                return image
            atlas = self.definitions[key]
            path = atlas.path if row is None else atlas.row_strips[row]
            encoded = self._encoded_size(path)
            pixels = self.pixel_size(key) if row is None else self.strip_pixel_size(key)

            def read_reserved() -> QImage:
                token = _reserved_source.set((
                    path, encoded, lambda size: resources.try_reserve_strip_scratch(revision, cache_key, size),
                ))
                try:
                    return self._read(key) if row is None else self._read_strip(key, row)
                finally:
                    _reserved_source.reset(token)

            image = resources.read_image(
                revision, cache_key, pixels * 4 + encoded, read_reserved,
                keep_for_composition=keep_for_composition, cache_raw=cache_raw,
            )
            if row is None:
                with self._lock:
                    if self._shared == shared:
                        self._shared_full_keys[key] = None
                        self._shared_full_keys.move_to_end(key)
                        if len(self._shared_full_keys) > _ATLAS_CACHE_COUNT:
                            self._shared_full_keys.popitem(last=False)
            return image
        with self._lock:
            image = self._local_images.get(cache_key)
            if image is not None:
                self._local_images.move_to_end(cache_key)
                return image
            if _cache_only.get():
                raise AtlasCacheMiss
            future = self._inflight.get(cache_key)
            owner = future is None
            if owner:
                future = self._inflight[cache_key] = Future()
            generation = self._generation
        # Keep evicted QImages alive until after the cache lock is released.
        victims: list[QImage] = []
        if not owner:
            image = future.result()
            with self._lock:
                if cache_key in self._local_images:
                    self._local_images.move_to_end(cache_key)
                else:
                    self._cache_image_locked(
                        cache_key, image, victims, is_full_atlas=row is None, generation=generation
                    )
            return image
        try:
            image = self._read(key) if row is None else self._read_strip(key, row)
            with self._lock:
                self._cache_image_locked(
                    cache_key, image, victims, is_full_atlas=row is None, generation=generation
                )
                future.set_result(image)
            return image
        except BaseException as error:
            future.set_exception(error)
            raise
        finally:
            with self._lock:
                self._inflight.pop(cache_key, None)

    def _read(self, key: str) -> QImage:
        atlas = self.definitions[key]
        image = _decode_atlas_image(atlas, self.dimensions[key])
        cells = self._body_cells[key]
        is_icon = key == self._icon_atlas
        if not is_icon and not cells:
            return image

        alpha = image.constBits()
        stride = image.bytesPerLine()
        alpha_offset = 3 if sys.byteorder == "little" else 0
        if is_icon and not _has_visible_pixel(
            alpha, stride, atlas, *self._icon_frame, 4, alpha_offset
        ):
            raise ValueError("iconFrame must select a visible atlas cell")
        for row, column in cells:
            if not _has_visible_pixel(
                alpha, stride, atlas, row, column, 4, alpha_offset
            ):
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
        return self._get_image(key)

    def icon(self) -> QImage:
        key = self._icon_atlas
        if self.definitions[key].row_strips:
            return self.cell(key, *self._icon_frame)
        return _cell(self._image(key), self.definitions[key], *self._icon_frame)

    def _frame_image(self, key: str) -> QImage:
        try:
            return self._image(key)
        except AtlasFrameError:
            raise
        except (OSError, ValueError) as error:
            raise AtlasFrameError(key, error) from error

    def cell(self, key: str, row: int, column: int) -> QImage:
        atlas = self.definitions[key]
        if atlas.row_strips:
            return _cell(self._strip_image(key, row), atlas, 0, column)
        return _cell(self._frame_image(key), atlas, row, column)

    def decode_for_scaling(self, key: str, row: int) -> QImage:
        """Only scaled multi-cell batches benefit from allocating a padded strip."""
        token = _scaling_strip.set(True)
        try:
            return self.decode_strip_transient(key, row)
        finally:
            _scaling_strip.reset(token)

    def decode_strip_transient(self, key: str, row: int) -> QImage:
        """Decode a row strip with single-flight deduplication without forcing LRU retention."""
        if self._shared is not None:
            return self._strip_image(key, row, keep_for_composition=True, cache_raw=False)

        cache_key = (key, row)
        with self._lock:
            image = self._local_images.get(cache_key)
            if image is not None:
                self._local_images.move_to_end(cache_key)
                return image
            future = self._inflight.get(cache_key)
            owner = future is None
            if owner:
                future = self._inflight[cache_key] = Future()
        if not owner:
            try:
                return future.result()
            except AtlasFrameError:
                raise
            except (OSError, ValueError) as error:
                raise AtlasFrameError(key, error) from error
        try:
            image = self._read_strip(key, row)
            future.set_result(image)
            return image
        except AtlasFrameError as error:
            future.set_exception(error)
            raise
        except (OSError, ValueError) as error:
            future.set_exception(error)
            raise AtlasFrameError(key, error) from error
        except BaseException as error:
            future.set_exception(error)
            raise
        finally:
            with self._lock:
                self._inflight.pop(cache_key, None)

    @staticmethod
    def scale_strip_cell(
        source: QImage,
        atlas: PetAtlasDefinition,
        local_row: int,
        column: int,
        target_w: int,
        target_h: int,
        *,
        mirror: bool = False,
    ) -> QImage:
        """Crop and smooth-scale one cell from *source* via a local zero-copy strided view."""
        cw, ch = atlas.cell_width, atlas.cell_height
        scaled: QImage | None = None
        ops = image_operations if source.sizeInBytes() >= 8 * _MIB else None
        if (
            source.format() == QImage.Format.Format_ARGB32_Premultiplied
            and (cw, ch) != (target_w, target_h)
            and 0 <= local_row
            and (local_row + 1) * ch <= source.height()
            and 0 <= column
            and (column + 1) * cw <= source.width()
        ):
            stride = source.bytesPerLine()
            offset = local_row * ch * stride + column * cw * 4
            buf = ops.strip_bits(source) if ops is not None else source.constBits()
            # QImage advertises all ch strides, including padding after the last pixel.
            required = offset + ch * stride
            if offset >= 0 and required <= len(buf):
                view = QImage(buf[offset:], cw, ch, stride, source.format())
                if ops is None:
                    scaled = view.scaled(target_w, target_h, Qt.AspectRatioMode.IgnoreAspectRatio,
                                         Qt.TransformationMode.SmoothTransformation)
                else:
                    scaled = ops.pixels(ops.scale, view, target_w, target_h,
                                        Qt.AspectRatioMode.IgnoreAspectRatio.value,
                                        Qt.TransformationMode.SmoothTransformation.value)
                del view
            del buf
        if scaled is None or scaled.isNull():
            cell = (_cell(source, atlas, local_row, column) if ops is None
                    else ops.pixels(ops.copy, source, column * cw, local_row * ch, cw, ch))
            if (cell.width(), cell.height()) != (target_w, target_h):
                aspect = Qt.AspectRatioMode.IgnoreAspectRatio
                transform = Qt.TransformationMode.SmoothTransformation
                if ops is None:
                    scaled = cell.scaled(target_w, target_h, aspect, transform)
                else:
                    scaled = ops.pixels(ops.scale, cell, target_w, target_h, aspect.value, transform.value)
                if scaled.isNull():
                    scaled = cell
            else:
                scaled = cell
        if mirror:
            scaled = scaled.flipped(Qt.Orientation.Horizontal)
        return scaled

    def read_cell_scaled(
        self,
        key: str,
        row: int,
        column: int,
        target_w: int,
        target_h: int,
        *,
        mirror: bool = False,
        transient: bool = False,
    ) -> QImage:
        """Crop and scale a single cell using a local strided view (zero native copy)."""
        atlas = self.definitions[key]
        if atlas.row_strips:
            source = self.decode_strip_transient(key, row) if transient else self._strip_image(key, row)
            local_row = 0
        else:
            source = self._frame_image(key)
            local_row = row
        return self.scale_strip_cell(
            source, atlas, local_row, column, target_w, target_h, mirror=mirror
        )

    def copy_cells(
        self, requested: dict[str, set[tuple[int, int]]]
    ) -> dict[str, dict[tuple[int, int], QImage]]:
        # Consume resident atlases before loading ones that could evict them.
        ordered_keys = sorted(requested, key=lambda key: not self.is_resident(key))
        cells = {}
        for key in ordered_keys:
            atlas = self.definitions[key]
            if atlas.row_strips:
                cells[key] = {
                    (row, column): _cell(self._strip_image(key, row), atlas, 0, column)
                    for row, column in requested[key]
                }
            else:
                image = self._frame_image(key)
                cells[key] = {
                    (row, column): _cell(image, atlas, row, column)
                    for row, column in requested[key]
                }
                del image
        return cells

    def clear(self) -> None:
        with self._lock:
            victims = self._local_images
            self._local_images = OrderedDict()
            self._shared_full_keys.clear()
            self._pixel_count = 0
            self._verified_rows.clear()
            self._generation += 1
        victims.clear()

    def validate(self) -> None:
        self.clear()
        for key, atlas in self.definitions.items():
            if atlas.row_strips:
                for row in range(len(atlas.row_strips)):
                    if self._shared is None:
                        self._read_strip(key, row)
                    else:
                        self._get_image(key, row)
            elif self._shared is not None:
                self._get_image(key)
            else:
                self._read(key)
