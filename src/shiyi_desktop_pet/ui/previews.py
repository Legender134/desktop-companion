"""Small detached portraits captured while a validated atlas is already in memory."""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import json
from math import sqrt
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice, QRect, QSaveFile, Qt
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter

_CACHE_VERSION = 1
_CACHE_METADATA = "DesktopCompanionPreview"
_AVATAR_SIDE = 72
_FIGURE_SIDE = 320
_FIGURE_PIXELS = 26_000
_FileStamp = tuple[int, int]


def _ink_bounds(image: QImage) -> QRect:
    """Find non-transparent bounds, including faint hair, in any image format."""
    width, height = image.width(), image.height()
    alpha_image = image.convertToFormat(QImage.Format.Format_Alpha8)
    if alpha_image.isNull():
        return QRect()
    alpha = alpha_image.constBits()
    stride = alpha_image.bytesPerLine()
    left, top, right, bottom = width, height, 0, 0
    for y in range(height):
        start = y * stride
        row = alpha[start:start + width].tobytes()
        opaque = row.lstrip(b"\0")
        if opaque:
            left = min(left, width - len(opaque))
            right = max(right, len(row.rstrip(b"\0")))
            top = min(top, y)
            bottom = y + 1
    return QRect(left, top, right - left, bottom - top) if bottom else QRect()


def _fit(image: QImage, width: int, height: int) -> QImage:
    return image.scaled(width, height, Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation)


def dominant_color(image: QImage) -> str:
    """Vote by hue, so a few bright outfit details survive a neutral background."""
    swatch = _fit(image, 24, 24)
    votes = Counter()
    for y in range(swatch.height()):
        for x in range(swatch.width()):
            hue, saturation, value, alpha = swatch.pixelColor(x, y).getHsv()
            if alpha > 160 and saturation >= 48 and value >= 48:
                votes[((hue + 7) % 360) // 15] += saturation
    if not votes:
        return "#68c4ae"
    hue = votes.most_common(1)[0][0] * 15
    return QColor.fromHsv(hue, 125, 218).name()


@dataclass(frozen=True, slots=True)
class PetPreview:
    avatar: QImage
    figure: QImage
    color: str


def _file_stamp(path: Path) -> _FileStamp | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_size, info.st_mtime_ns


@dataclass(frozen=True, slots=True)
class _PreviewSource:
    pet_id: str
    manifest: Path
    atlas: Path
    frame: tuple[int, int]
    manifest_stamp: _FileStamp | None
    atlas_stamp: _FileStamp | None

    def matches(self) -> bool:
        return (
            self.manifest_stamp is not None and self.atlas_stamp is not None
            and self.manifest_stamp == _file_stamp(self.manifest)
            and self.atlas_stamp == _file_stamp(self.atlas)
        )

    def fingerprint(self) -> str | None:
        if self.manifest_stamp is None or self.atlas_stamp is None:
            return None
        return json.dumps((
            _CACHE_VERSION, self.pet_id, str(self.manifest.absolute()),
            *self.manifest_stamp, self.atlas.name, *self.atlas_stamp, self.frame,
        ), separators=(",", ":"))


def _read_cached_preview(path: Path, fingerprint: str) -> PetPreview | None:
    try:
        if path.stat().st_size > 256 * 1024:
            return None
    except OSError:
        return None
    reader = QImageReader(str(path), b"png")
    reader.setAutoDetectImageFormat(False)
    size = reader.size()
    if not (0 < size.width() <= _AVATAR_SIDE + _FIGURE_SIDE and 0 < size.height() <= _FIGURE_SIDE):
        return None
    image = reader.read()
    if image.isNull():
        return None
    try:
        key, color, aw, ah, fw, fh = json.loads(image.text(_CACHE_METADATA))
        if not (
            key == fingerprint and isinstance(color, str) and QColor(color).isValid()
            and all(type(value) is int for value in (aw, ah, fw, fh))
            and 0 < aw <= _AVATAR_SIDE and 0 < ah <= _AVATAR_SIDE
            and 0 < fw <= _FIGURE_SIDE and 0 < fh <= _FIGURE_SIDE
            and fw * fh <= _FIGURE_PIXELS
            and image.width() == aw + fw and image.height() == max(ah, fh)
        ):
            return None
    except (RecursionError, TypeError, ValueError):
        return None
    return PetPreview(image.copy(0, 0, aw, ah), image.copy(aw, 0, fw, fh), color)


def encode_preview_png(preview: PetPreview, fingerprint: str) -> bytes:
    """Encode both images into the cache format without accessing the filesystem."""
    aw, ah = preview.avatar.width(), preview.avatar.height()
    fw, fh = preview.figure.width(), preview.figure.height()
    image = QImage(aw + fw, max(ah, fh), QImage.Format.Format_RGBA8888)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
    painter.drawImage(0, 0, preview.avatar)
    painter.drawImage(aw, 0, preview.figure)
    painter.end()
    image.setText(_CACHE_METADATA, json.dumps((fingerprint, preview.color, aw, ah, fw, fh)))
    buffer = QBuffer()
    if buffer.open(QIODevice.OpenModeFlag.WriteOnly) and image.save(buffer, "PNG"):
        return bytes(buffer.data())
    return b""


def _write_cached_preview(path: Path, data: bytes) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    output = QSaveFile(str(path))
    if output.open(QIODevice.OpenModeFlag.WriteOnly):
        if output.write(data) == len(data):
            output.commit()
        else:
            output.cancelWriting()


@dataclass(frozen=True, slots=True)
class _PendingPreview:
    load_icon: Callable[[], QImage | None]
    cache_path: Path
    fingerprint: str | None
    source: _PreviewSource


def prepare_preview(pet_id: str, icon: QImage | None) -> PetPreview | None:
    """Crop and sample a detached image. Safe to run on a decode worker."""
    if not isinstance(icon, QImage) or icon.isNull():
        return None
    bounds = _ink_bounds(icon)
    if bounds.isEmpty():
        return None
    body = icon.copy(bounds)
    upper = body.copy(0, 0, body.width(), max(1, round(body.height() * .52)))
    shoulders = upper.copy(_ink_bounds(upper))
    head = shoulders
    if pet_id == "shiyi":
        # Her curled tail rises beside the right ear in the icon frame.
        side = min(shoulders.height(), max(1, round(body.width() * .56)))
        head = shoulders.copy(0, 0, side, side)
    elif shoulders.width() < shoulders.height() * .62:
        # A tall standing figure needs a closer cut. Keep the full upper
        # region for chibi figures with a crown or a high hair ornament.
        head = shoulders.copy(0, 0, shoulders.width(), shoulders.width())
    # Budget pixels, not a fixed bounding box: slender figures can retain
    # nearly twice as much vertical detail at the same storage cost.
    width, height = body.width(), body.height()
    scale = min(1., sqrt(_FIGURE_PIXELS / (width * height)), _FIGURE_SIDE / max(width, height))
    figure = _fit(body, max(1, int(width * scale)), max(1, int(height * scale)))
    return PetPreview(_fit(head, _AVATAR_SIDE, _AVATAR_SIDE), figure, dominant_color(head))


@dataclass(frozen=True, slots=True)
class PreparedPreview:
    pending: _PendingPreview
    preview: PetPreview | None
    png: bytes


def prepare_pending_preview(pending: _PendingPreview, image: QImage | None) -> PreparedPreview:
    """Worker half of warmup. Publication and source checks stay with the store."""
    preview = prepare_preview(pending.source.pet_id, image)
    png = encode_preview_png(preview, pending.fingerprint) if preview and pending.fingerprint else b""
    return PreparedPreview(pending, preview, png)


class PetPreviewStore:
    def __init__(self, cache_dir: Path | None = None):
        self._cache_dir = cache_dir
        self._by_id: dict[str, PetPreview] = {}
        self._pending: dict[str, _PendingPreview] = {}

    def get(self, pet_id: str) -> PetPreview | None:
        return self._by_id.get(pet_id)

    def prepare(
        self, source: _PreviewSource, load_icon: Callable[[], QImage | None],
    ) -> None:
        """Read the small disk preview or queue the atlas decode for later."""
        assert self._cache_dir is not None
        name = sha256(source.pet_id.encode("utf-8")).hexdigest()
        path = self._cache_dir / f"{name}.png"
        fingerprint = source.fingerprint()
        preview = _read_cached_preview(path, fingerprint) if fingerprint is not None else None
        if preview is None or not source.matches():
            self._pending[source.pet_id] = _PendingPreview(load_icon, path, fingerprint, source)
        else:
            self._by_id[source.pet_id] = preview

    @property
    def has_pending(self) -> bool:
        return bool(self._pending)

    def warm_next(self) -> None:
        if self._pending:
            self.ensure(next(iter(self._pending)))

    def next_pending(self) -> _PendingPreview | None:
        return next(iter(self._pending.values()), None)

    def finish_pending(self, pending: _PendingPreview, image: QImage | PreparedPreview | None) -> None:
        pet_id = pending.source.pet_id
        if self._pending.get(pet_id) is not pending:
            return
        if isinstance(image, PreparedPreview):
            if image.pending is not pending:
                return
            self._pending.pop(pet_id)
            if image.preview is not None and pending.source.matches():
                self._by_id[pet_id] = image.preview
                if image.png:
                    _write_cached_preview(pending.cache_path, image.png)
        else:
            self.capture(pet_id, image if pending.source.matches() else None)

    def ensure(self, pet_id: str) -> PetPreview | None:
        pending = self._pending.get(pet_id)
        if pending is not None:
            self.capture(pet_id, pending.load_icon())
        return self.get(pet_id)

    def discard(self, pet_id: str) -> None:
        self._by_id.pop(pet_id, None)
        self._pending.pop(pet_id, None)

    def capture(self, pet_id: str, icon: QImage | None) -> None:
        pending = self._pending.pop(pet_id, None)
        preview = prepare_preview(pet_id, icon)
        if preview is None:
            return
        self._by_id[pet_id] = preview
        if pending is not None and pending.fingerprint is not None and pending.source.matches():
            data = encode_preview_png(preview, pending.fingerprint)
            if data:
                _write_cached_preview(pending.cache_path, data)

    @property
    def byte_count(self) -> int:
        return sum(p.avatar.sizeInBytes() + p.figure.sizeInBytes() for p in self._by_id.values())
