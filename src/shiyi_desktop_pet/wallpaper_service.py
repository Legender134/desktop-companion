"""Wallpaper catalog, verified originals, and non-blocking Qt requests."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from dataclasses import dataclass, replace
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import re
import sys
import tempfile
import threading
from time import monotonic
from typing import Any
import urllib.error
from urllib.parse import urlsplit
import urllib.request
from uuid import uuid4

from PySide6.QtCore import QByteArray, QBuffer, QFile, QIODevice, QObject, Qt, Signal, Slot
from PySide6.QtGui import QImageReader

from ._pack_archive_io import (
    checked_directory, contained_path, open_http, read_bounded, stream_download,
    throttled_download_progress, validate_http_url,
)
from .product import PRODUCT_VERSION, resolve_server_url
from .update_service import DownloadCancelledError, format_size

_LOGGER = logging.getLogger(__name__)
_MAX_WALLPAPER_BYTES = 64 * 1024 * 1024  # 64 MiB lossless cap
_MAX_CATALOG_BYTES = 256 * 1024
_MAX_CATALOG_ENTRIES = 256
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_DIGEST = re.compile(r"[0-9a-fA-F]{64}")
_IMAGE_EXTENSIONS = {
    "image/png": (".png",),
    "image/jpeg": (".jpg", ".jpeg"),
    "image/webp": (".webp",),
}
_IMAGE_FORMATS = {
    b"png": "image/png",
    b"jpeg": "image/jpeg",
    b"webp": "image/webp",
}


@dataclass(frozen=True, slots=True)
class WallpaperAsset:
    pet_id: str
    filename: str
    default_save_name: str
    title: str
    resolution: str
    size_bytes: int
    sha256: str
    id: str = ""
    form_id: str | None = None
    mime_type: str = "image/png"
    width: int = 3840
    height: int = 2160
    is_default: bool = True

    @property
    def extension(self) -> str:
        return _IMAGE_EXTENSIONS[self.mime_type][0] if self.mime_type else Path(self.filename).suffix


_BUILTIN_SONGYU = WallpaperAsset(
    pet_id="songyu",
    filename="songyu_wallpaper_4k.png",
    default_save_name="宋玉_4K原画壁纸.png",
    title="宋玉 4K 原画壁纸",
    resolution="3840×2160",
    size_bytes=9_100_329,
    sha256="590747789d5d20f60da63be80d7f185ff46905c61b36c2bdb2fc1d5905de0b76",
    mime_type="image/png",
    width=3840,
    height=2160,
    is_default=True,
)
PET_WALLPAPERS: dict[str, WallpaperAsset] = {"songyu": _BUILTIN_SONGYU}


def wallpaper_for_pet(pet_id: str) -> WallpaperAsset | None:
    return PET_WALLPAPERS.get(pet_id)


def _identify_legacy_asset(asset: WallpaperAsset) -> WallpaperAsset:
    return replace(asset, id=Path(asset.filename).stem) if not asset.id else asset


def _legacy_catalog_assets() -> tuple[WallpaperAsset, ...]:
    return tuple(_identify_legacy_asset(asset) for asset in PET_WALLPAPERS.values())


def _server_base(server_url: str | None) -> str:
    base = validate_http_url(resolve_server_url(server_url), pack_name="原画壁纸").rstrip("/")
    if urlsplit(base).query or urlsplit(base).fragment:
        raise ValueError("壁纸服务地址不能包含查询参数或片段。")
    return base


def _valid_filename(name: object) -> bool:
    return (isinstance(name, str) and bool(_FILENAME.fullmatch(name))
            and ".." not in name and not name.endswith(".") and not PureWindowsPath(name).is_reserved())


def wallpaper_download_url(asset: WallpaperAsset, server_url: str | None = None) -> str:
    if not _valid_filename(asset.filename):
        raise ValueError("壁纸文件名无效。")
    return f"{_server_base(server_url)}/downloads/wallpapers/{asset.filename}"


def _https_url(url: str) -> str:
    url = validate_http_url(url, pack_name="原画壁纸")
    if urlsplit(url).scheme != "https":
        raise ValueError("壁纸服务必须保持 HTTPS 连接。")
    return url


class _HttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, _https_url(newurl))


def _open_wallpaper_http(request: urllib.request.Request, timeout: float, opener: Callable[..., Any] | None):
    if urlsplit(request.full_url).scheme == "https":
        if opener is None:
            opener = urllib.request.build_opener(_HttpsRedirectHandler()).open
        response = opener(request, timeout=timeout)
        try:
            _https_url(response.geturl())
        except Exception:
            response.close()
            raise
        return response
    return (opener or open_http)(request, timeout=timeout)


def _valid_dimensions(width: object, height: object) -> bool:
    return (type(width) is int and type(height) is int
            and 0 < width <= 16_384 and 0 < height <= 16_384 and width * height <= 100_000_000)


def _valid_image_metadata(asset: WallpaperAsset) -> bool:
    return (_valid_filename(asset.filename) and isinstance(asset.mime_type, str) and asset.mime_type in _IMAGE_EXTENSIONS
            and Path(asset.filename).suffix.lower() in _IMAGE_EXTENSIONS[asset.mime_type]
            and _valid_dimensions(asset.width, asset.height))


def _valid_download_metadata(asset: WallpaperAsset) -> bool:
    return (_valid_image_metadata(asset) and isinstance(asset.sha256, str) and bool(_DIGEST.fullmatch(asset.sha256))
            and type(asset.size_bytes) is int and 0 < asset.size_bytes <= _MAX_WALLPAPER_BYTES)


def _pinned_legacy_asset(asset: WallpaperAsset) -> bool:
    pinned = _BUILTIN_SONGYU
    return (asset.pet_id == pinned.pet_id and asset.form_id is None and asset.filename == pinned.filename
            and asset.sha256 == pinned.sha256 and asset.size_bytes == pinned.size_bytes
            and asset.mime_type == pinned.mime_type and (asset.width, asset.height) == (pinned.width, pinned.height))


def _catalog_asset(row: object) -> WallpaperAsset:
    if not isinstance(row, dict) or "form_id" not in row:
        raise ValueError("壁纸条目无效。")
    asset_id, pet_id, form_id = row.get("id"), row.get("pet_id"), row.get("form_id")
    ids = (asset_id, pet_id) if form_id is None else (asset_id, pet_id, form_id)
    title, filename, mime_type = row.get("title"), row.get("filename"), row.get("mime_type")
    width, height = row.get("width"), row.get("height")
    size, sha256, is_default = row.get("size_bytes"), row.get("sha256"), row.get("is_default")
    if (any(not isinstance(value, str) or not _IDENTIFIER.fullmatch(value) for value in ids)
            or not isinstance(title, str) or not title.strip() or len(title) > 160
            or any(ord(char) < 32 or 127 <= ord(char) <= 159 or 0xD800 <= ord(char) <= 0xDFFF for char in title)
            or not isinstance(mime_type, str) or not isinstance(sha256, str) or not _DIGEST.fullmatch(sha256)
            or type(size) is not int or not 0 < size <= _MAX_WALLPAPER_BYTES or type(is_default) is not bool):
        raise ValueError("壁纸条目无效。")
    asset = WallpaperAsset(
        pet_id=pet_id, filename=filename, default_save_name=filename, title=title.strip(),
        resolution=f"{width}×{height}", size_bytes=size, sha256=sha256.lower(),
        id=asset_id, form_id=form_id, mime_type=mime_type, width=width, height=height, is_default=is_default,
    )
    if not _valid_image_metadata(asset):
        raise ValueError("壁纸文件名、图像格式或尺寸无效。")
    return asset


@dataclass(frozen=True, slots=True)
class _CatalogSnapshot:
    revision: str
    assets: tuple[WallpaperAsset, ...]
    trusted: bool


def _parse_catalog(payload: object, *, trusted: bool) -> _CatalogSnapshot:
    if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int or payload["schema_version"] != 1:
        raise ValueError("壁纸目录版本无效。")
    revision, rows = payload.get("revision"), payload.get("wallpapers")
    if not isinstance(revision, str) or not revision.strip() or len(revision) > 128:
        raise ValueError("壁纸目录修订号无效。")
    if not isinstance(rows, list) or len(rows) > _MAX_CATALOG_ENTRIES:
        raise ValueError("壁纸目录条目数量无效。")
    assets = tuple(_catalog_asset(row) for row in rows)
    defaults = [(asset.pet_id, asset.form_id) for asset in assets if asset.is_default]
    if len({asset.id for asset in assets}) != len(assets) or len(set(defaults)) != len(defaults):
        raise ValueError("壁纸目录包含重复标识或默认壁纸。")
    return _CatalogSnapshot(revision, assets, trusted)


class WallpaperCatalog:
    """Validated metadata and content-addressed originals for the active storage root."""

    def __init__(
        self, storage_root: Path, *, server_url: str | None = None, opener: Callable[..., Any] | None = None,
    ) -> None:
        self.server_url = resolve_server_url(server_url)
        try:
            self.server_url = self._api_base = _server_base(self.server_url)
        except ValueError:
            self._api_base = None
        self._opener = opener
        self._trusted_source = self._api_base is not None and urlsplit(self._api_base).scheme == "https"
        self.set_storage_root(storage_root)

    def set_storage_root(self, storage_root: Path) -> None:
        self.storage_root = Path(storage_root).absolute()
        self._snapshot = self._load_cache()
        self._legacy_confirmed = False

    @property
    def assets(self) -> tuple[WallpaperAsset, ...]:
        snapshot = self._snapshot
        return _legacy_catalog_assets() if snapshot is None else snapshot.assets

    @property
    def revision(self) -> str | None:
        snapshot = self._snapshot
        return snapshot.revision if snapshot is not None else None

    def by_id(self, asset_id: str) -> WallpaperAsset | None:
        return next((asset for asset in self.assets if asset.id == asset_id), None)

    def for_pet(self, pet_id: str, form_id: str | None = None) -> tuple[WallpaperAsset, ...]:
        return tuple(asset for asset in self.assets
                     if asset.pet_id == pet_id and (form_id is None or asset.form_id in (None, form_id)))

    def default_for(self, pet_id: str, form_id: str | None = None, *, trusted_only: bool = False) -> WallpaperAsset | None:
        snapshot = self._snapshot
        assets = _legacy_catalog_assets() if snapshot is None else snapshot.assets
        candidates = {
            asset.form_id: asset for asset in assets
            if asset.pet_id == pet_id and asset.is_default
            and (not trusted_only or self._is_trusted(asset, snapshot, self._legacy_confirmed))
        }
        return candidates.get(form_id) or candidates.get(None)

    @staticmethod
    def _is_trusted(asset: WallpaperAsset, snapshot: _CatalogSnapshot | None, legacy_confirmed: bool) -> bool:
        if snapshot is None:
            return legacy_confirmed and asset in _legacy_catalog_assets() and _pinned_legacy_asset(asset)
        return asset in snapshot.assets and (snapshot.trusted or _pinned_legacy_asset(asset))

    def is_trusted(self, asset: WallpaperAsset) -> bool:
        return self._is_trusted(asset, self._snapshot, self._legacy_confirmed)

    def _catalog_path(self) -> Path:
        return contained_path(self.storage_root, "wallpapers", "catalog.json")

    def object_path(self, asset: WallpaperAsset) -> Path:
        if not _valid_download_metadata(asset):
            raise ValueError("壁纸缓存标识无效。")
        return contained_path(self.storage_root, "wallpapers", "objects", f"{asset.sha256.lower()}{asset.extension}")

    def _load_cache(self) -> _CatalogSnapshot | None:
        try:
            with self._catalog_path().open("rb") as source:
                cache = json.loads(read_bounded(source, _MAX_CATALOG_BYTES, label="壁纸目录"))
            if isinstance(cache, dict) and cache.get("source") == self.server_url:
                return _parse_catalog(cache.get("catalog"), trusted=self._trusted_source)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError) as error:
            _LOGGER.warning("Ignoring invalid wallpaper catalog cache: %s", error)
        return None

    def refresh(self, *, timeout: float = 10, cancel_event: threading.Event | None = None) -> bool:
        """Refresh atomically in a worker, retaining the current snapshot on errors."""
        if self._api_base is None:
            return False
        request = urllib.request.Request(
            f"{self._api_base}/api/v1/wallpapers",
            headers={"Accept": "application/json", "User-Agent": f"DesktopCompanion/{PRODUCT_VERSION}"},
        )
        try:
            _check_cancelled(cancel_event)
            with _open_wallpaper_http(request, timeout, self._opener) as response:
                status = getattr(response, "status", 200)
                if status == 404:
                    return self._confirm_legacy(cancel_event)
                if status != 200:
                    return False
                payload = json.loads(read_bounded(response, _MAX_CATALOG_BYTES, label="壁纸目录"))
            snapshot = _parse_catalog(payload, trusted=self._trusted_source)
            # The wrapper binds an offline snapshot to its configured service origin.
            encoded = json.dumps({"source": self.server_url, "catalog": payload},
                                 ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(encoded) > _MAX_CATALOG_BYTES:
                raise ValueError("壁纸目录超过缓存大小上限。")
            _check_cancelled(cancel_event)
            self._save_cache(encoded, cancel_event)
            self._snapshot = snapshot
            return True
        except DownloadCancelledError:
            return False
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return self._confirm_legacy(cancel_event)
            _LOGGER.warning("Wallpaper catalog returned HTTP %s", error.code)
            return False
        except (OSError, ValueError, RecursionError) as error:
            _LOGGER.warning("Wallpaper catalog refresh failed: %s", error)
            return False

    def _confirm_legacy(self, cancel_event: threading.Event | None) -> bool:
        if self._snapshot is not None or self._legacy_confirmed or (cancel_event is not None and cancel_event.is_set()):
            return False
        self._legacy_confirmed = True
        return True

    def _save_cache(self, encoded: bytes, cancel_event: threading.Event | None) -> None:
        destination = self._catalog_path()
        checked_directory(destination.parent, create=True)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".catalog-", suffix=".tmp", delete=False) as temp:
                temp_path = Path(temp.name)
                temp.write(encoded)
            _check_cancelled(cancel_event)
            os.replace(temp_path, self._catalog_path())
            temp_path = None
        finally:
            _remove_temporary_file(temp_path)


def apply_windows_desktop_wallpaper(image_path: Path) -> bool:
    """Set the saved image as the current Windows desktop wallpaper."""
    if sys.platform != "win32" or not image_path.is_file():
        return False
    spi_setdeskwallpaper = 0x0014
    spif_updateinifile = 0x01
    spif_sendchange = 0x02
    resolved = str(image_path.resolve())
    return bool(
        ctypes.windll.user32.SystemParametersInfoW(
            spi_setdeskwallpaper, 0, resolved, spif_updateinifile | spif_sendchange
        )
    )


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelledError("已取消下载。")


def _remove_temporary_file(path: Path | None) -> None:
    if path is not None:
        try:
            contained_path(path.parent, path.name).unlink(missing_ok=True)
        except (OSError, ValueError) as error:
            _LOGGER.warning("Could not remove wallpaper temporary file %s: %s", path, error)


# Only successful decodes of the exact bytes are reusable. Never cache paths
# or pixels. Consumers still check the digest, format, dimensions and animation.
_decoded_images: dict[str, None] = {}
_decode_lock = threading.Lock()


def image_was_decoded(digest: str) -> bool:
    with _decode_lock:
        return digest in _decoded_images


def remember_decoded_image(digest: str) -> None:
    with _decode_lock:
        _decoded_images[digest] = None
        if len(_decoded_images) > _MAX_CATALOG_ENTRIES:
            del _decoded_images[next(iter(_decoded_images))]


def configure_wallpaper_reader(reader: QImageReader, header: bytes) -> bytes | None:
    """Select a supported decoder from the bytes, even for an extensionless Windows cache file."""
    # A full Qt installation can probe SVG even for a PNG. Its signal hookup
    # can deadlock with GUI signal teardown while the worker holds the GIL.
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        kind = b"png"
    elif header.startswith(b"\xff\xd8"):
        kind = b"jpeg"
    elif header.startswith(b"BM"):
        kind = b"bmp"
    elif header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        kind = b"webp"
    else:
        return None
    reader.setFormat(kind)
    reader.setAutoDetectImageFormat(False)
    return kind


def _verify_image(path: Path, asset: WallpaperAsset, cancel_event: threading.Event | None = None) -> None:
    device = QFile(os.fspath(path))
    if not device.open(QIODevice.OpenModeFlag.ReadOnly):
        raise RuntimeError("无法读取壁纸图像。")
    try:
        # Bind the successful decode to exactly the bytes hashed, even if
        # the cache path is replaced while it is being verified.
        content = QByteArray()
        digest = hashlib.sha256()
        while content.size() < asset.size_bytes:
            _check_cancelled(cancel_event)
            chunk = device.read(min(1024 * 1024, asset.size_bytes - content.size()))
            if not chunk:
                break
            digest.update(chunk)
            content.append(chunk)
        if (content.size() != asset.size_bytes or not device.atEnd()
                or not hmac.compare_digest(digest.hexdigest(), asset.sha256.lower())):
            raise RuntimeError("壁纸校验失败（SHA-256 不一致），请重试下载")
        _check_cancelled(cancel_event)
        source = QBuffer(content)
        source.open(QIODevice.OpenModeFlag.ReadOnly)
        reader = QImageReader(source)
        kind = configure_wallpaper_reader(reader, bytes(content.left(12)))
        if kind is None or _IMAGE_FORMATS.get(kind) != asset.mime_type:
            raise RuntimeError("壁纸格式或图像尺寸与目录不一致。")
        size = reader.size()
        if (size.width(), size.height()) != (asset.width, asset.height):
            raise RuntimeError("壁纸格式或图像尺寸与目录不一致。")
        if image_was_decoded(asset.sha256.lower()):
            return
        image = reader.read()
        if image.isNull() or image.size() != size:
            raise RuntimeError("无法解码壁纸图像。")
        remember_decoded_image(asset.sha256.lower())
    finally:
        device.close()


def _cached_object_is_valid(path: Path, asset: WallpaperAsset, cancel_event: threading.Event | None) -> bool:
    try:
        _check_cancelled(cancel_event)
        _verify_image(path, asset, cancel_event)
        _check_cancelled(cancel_event)
        return True
    except DownloadCancelledError:
        raise
    except (OSError, RuntimeError):
        return False


def _save_wallpaper(
    source, asset: WallpaperAsset, destination: Path, *,
    on_progress: Callable[[int, int], None] | None, cancel_event: threading.Event | None, verify_image: bool,
    on_commit: Callable[[Path], None] | None = None,
) -> Path:
    destination = Path(destination)
    target = contained_path(destination.parent, destination.name)
    checked_directory(target.parent, create=True)
    report_progress = throttled_download_progress(on_progress)
    tmp_path = None
    try:
        _check_cancelled(cancel_event)
        report_progress(0, asset.size_bytes)
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=".wallpaper-", suffix=".tmp", delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            downloaded, actual_sha = stream_download(
                source, tmp_file, max_bytes=_MAX_WALLPAPER_BYTES, expected_size=asset.size_bytes,
                progress_cb=report_progress, check_cancelled=lambda: _check_cancelled(cancel_event),
                disk_path=target.parent, label="原画壁纸", error_type=RuntimeError,
            )
        if downloaded <= 0:
            raise RuntimeError("服务器返回了空的壁纸文件")
        if asset.sha256 and not hmac.compare_digest(actual_sha, asset.sha256.lower()):
            raise RuntimeError("壁纸校验失败（SHA-256 不一致），请重试下载")
        if verify_image:
            _check_cancelled(cancel_event)
            _verify_image(tmp_path, asset, cancel_event)
        target = contained_path(target.parent, target.name)
        _check_cancelled(cancel_event)
        os.replace(tmp_path, target)
        tmp_path = None
        if on_commit is not None:
            on_commit(destination)
        report_progress(downloaded, downloaded)
        return destination
    finally:
        _remove_temporary_file(tmp_path)


def download_wallpaper(
    asset: WallpaperAsset,
    destination: Path,
    *,
    server_url: str | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    opener: Callable[..., Any] | None = None,
    timeout: float = 60,
    cancel_event: threading.Event | None = None,
    _legacy: bool = False,
    _on_commit: Callable[[Path], None] | None = None,
) -> Path:
    """Stream original bytes and verify the digest and any declared image metadata."""
    url = wallpaper_download_url(asset, server_url)
    verify_image = bool(asset.id) and not _legacy
    if verify_image and not _valid_download_metadata(asset):
        raise ValueError("壁纸元数据无效。")
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/octet-stream", "User-Agent": f"DesktopCompanion/{PRODUCT_VERSION}"},
    )
    try:
        _check_cancelled(cancel_event)
        with _open_wallpaper_http(request, timeout, opener) as response:
            if getattr(response, "status", 200) != 200:
                raise RuntimeError("服务器未返回完整的壁纸文件。")
            content_type = getattr(response, "headers", {}).get("Content-Type", "").split(";", 1)[0].strip().lower()
            if verify_image and content_type not in {"", "application/octet-stream", asset.mime_type}:
                raise RuntimeError("服务器响应的壁纸格式与目录不一致。")
            return _save_wallpaper(
                response, asset, destination, on_progress=on_progress,
                cancel_event=cancel_event, verify_image=verify_image, on_commit=_on_commit,
            )
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"服务器返回 HTTP {error.code}，请稍后再试") from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"无法连接壁纸服务器：{error.reason}") from error


@dataclass(frozen=True, slots=True)
class VerifiedWallpaper:
    """A managed original and the digest its consumer should verify before applying."""

    path: Path
    sha256: str


@dataclass(frozen=True, slots=True)
class _DownloadRequest:
    id: str
    asset: WallpaperAsset
    destination: Path | None
    cancel_event: threading.Event
    legacy: bool
    notify_pet: bool
    automatic: bool
    failed: Callable[[], None] | None
    done: Callable[[VerifiedWallpaper | None], None] | None


@dataclass(frozen=True, slots=True)
class _OfficialRequest:
    pet_id: str
    form_id: str | None
    done: Callable[[VerifiedWallpaper | None], None]
    failed: Callable[[], None] | None


class WallpaperDownloadController(QObject):
    """Deliver request results on the GUI thread without retaining windows."""

    stateChanged = Signal()
    catalogChanged = Signal()
    completed = Signal(str, str)  # pet_id, saved_path
    failed = Signal(str, str)  # pet_id, error_message
    assetProgress = Signal(str, str, int, int)  # asset_id, request_id, downloaded, total
    assetCompleted = Signal(str, str, str)  # asset_id, request_id, saved_path
    exportCompleted = Signal(str, str, str)  # asset_id, request_id, saved_path
    assetFailed = Signal(str, str, str)  # asset_id, request_id, error_message
    assetCancelled = Signal(str, str)  # asset_id, request_id
    _progressRelay = Signal(str, int, int)
    _doneRelay = Signal(str, str, str, bool)  # request_id, saved_path, error_message, cancelled
    _catalogRelay = Signal(bool)

    def __init__(
        self,
        *,
        server_url: str | None = None,
        logger: logging.Logger | None = None,
        parent: QObject | None = None,
        opener: Callable[..., Any] | None = None,
        catalog: WallpaperCatalog | None = None,
    ) -> None:
        super().__init__(parent)
        self._server_url = server_url
        self._logger = logger or _LOGGER
        self._opener = opener
        self.catalog = catalog
        self.storage_switch_in_progress: Callable[[], bool] = lambda: False
        self._active: _DownloadRequest | None = None
        self._active_pet_id: str | None = None
        self._bytes_downloaded = 0
        self._bytes_total = 0
        self._message = ""
        self._worker: threading.Thread | None = None
        self._catalog_worker: threading.Thread | None = None
        self._catalog_cancel: threading.Event | None = None
        self._pending_official: _OfficialRequest | None = None
        self._retiring: dict[str, threading.Thread] = {}
        self._stopped = False
        self.progress_pet_id: str | None = None
        self.progress_asset_id: str | None = None
        self.progress_request_id: str | None = None
        self._progressRelay.connect(self._on_progress, Qt.ConnectionType.QueuedConnection)
        self._doneRelay.connect(self._on_done, Qt.ConnectionType.QueuedConnection)
        self._catalogRelay.connect(self._on_catalog_done, Qt.ConnectionType.QueuedConnection)

    @property
    def busy(self) -> bool:
        return self.download_busy or self.catalog_busy or self._active is not None or bool(self._retiring)

    @property
    def download_busy(self) -> bool:
        """Manual download guard. Automatic jobs yield immediately to explicit requests."""
        return self._active is not None and not self._active.automatic

    @property
    def catalog_busy(self) -> bool:
        return self._catalog_worker is not None

    @property
    def active_pet_id(self) -> str | None:
        return self._active_pet_id

    @property
    def active_asset_id(self) -> str | None:
        return self._active.asset.id if self._active is not None else None

    @property
    def active_request_id(self) -> str | None:
        return self._active.id if self._active is not None else None

    @property
    def message(self) -> str:
        return self._message

    @property
    def progress_percent(self) -> int | None:
        if self._bytes_total <= 0:
            return None
        return min(100, self._bytes_downloaded * 100 // self._bytes_total)

    def start_download(self, pet_id: str, destination: Path) -> bool:
        catalog = self.catalog
        asset = catalog.default_for(pet_id) if catalog is not None else wallpaper_for_pet(pet_id)
        if asset is None:
            return False
        legacy = catalog is None or catalog.revision is None
        return self._start_download(_identify_legacy_asset(asset), Path(destination),
                                    legacy=legacy, notify_pet=True) is not None

    @property
    def _cancel_event(self) -> threading.Event | None:
        return self._active.cancel_event if self._active is not None else None

    def start_asset_download(
        self, asset: WallpaperAsset, destination: Path | None = None, *, automatic: bool = False,
        done: Callable[[VerifiedWallpaper | None], None] | None = None,
    ) -> str | None:
        return self._start_download(asset, destination, automatic=automatic, done=done)

    def set_storage_root(self, storage_root: Path) -> None:
        if self.busy:
            raise RuntimeError("壁纸服务正在使用当前资源目录。")
        if self.catalog is None:
            self.catalog = WallpaperCatalog(storage_root, server_url=self._server_url, opener=self._opener)
        else:
            self.catalog.set_storage_root(storage_root)
        self.catalogChanged.emit()

    def refresh_catalog(self) -> bool:
        catalog = self.catalog
        if self._stopped or catalog is None or self.catalog_busy or self.storage_switch_in_progress():
            return False
        cancel_event = self._catalog_cancel = threading.Event()

        def worker() -> None:
            success = False
            try:
                success = catalog.refresh(cancel_event=cancel_event)
            except Exception as error:
                self._logger.warning("Wallpaper catalog refresh failed: %s", error)
            self._emit_from_worker(self._catalogRelay, success)

        self._catalog_worker = threading.Thread(target=worker, name="wallpaper-catalog", daemon=True)
        try:
            self._catalog_worker.start()
        except RuntimeError as error:
            self._catalog_worker = self._catalog_cancel = None
            self._logger.warning("Could not start wallpaper catalog refresh: %s", error)
            return False
        self.stateChanged.emit()
        return True

    @Slot(bool)
    def _on_catalog_done(self, success: bool) -> None:
        if self._stopped:
            return
        self._catalog_worker = self._catalog_cancel = None
        if success:
            self.catalogChanged.emit()
        self.stateChanged.emit()
        self._start_pending_official()

    def has_official_candidate(self, pet_id: str, form_id: str | None) -> bool:
        return self.catalog_busy or (
            self.catalog is not None and self.catalog.default_for(pet_id, form_id, trusted_only=True) is not None
        )

    def cancel_official(self, done: Callable | None = None) -> None:
        """Retire only matching automatic work. Keep storage leased until I/O exits."""
        pending, active = self._pending_official, self._active
        if pending is not None and (done is None or pending.done is done):
            self._pending_official = None
            pending.done(None)
        if active is not None and active.automatic and (done is None or active.done is done):
            active.cancel_event.set()
            if self._worker is not None:
                self._retiring[active.id] = self._worker
            self._worker = self._active = self._active_pet_id = None
            self._bytes_downloaded = self._bytes_total = 0
            self._message = ""
            if active.done is not None:
                active.done(None)
            self.assetCancelled.emit(active.asset.id, active.id)
            self.stateChanged.emit()

    def request_official(
        self, pet_id: str, form_id: str | None, done: Callable[[VerifiedWallpaper | None], None],
        *, failed: Callable[[], None] | None = None,
    ) -> Callable[[], None] | None:
        """Fetch the latest default. The returned cancellation is scoped to this request."""
        if self._stopped or self.catalog is None or self.storage_switch_in_progress():
            done(None)
            return None
        self.cancel_official()
        # A caller may reuse the same callback for successive requests.
        pending = _OfficialRequest(pet_id, form_id, lambda result: done(result), failed)
        self._pending_official = pending
        self._start_pending_official()
        return lambda: self.cancel_official(pending.done)

    def _start_pending_official(self) -> None:
        if self._stopped or self.busy or self._pending_official is None:
            return
        pending, self._pending_official = self._pending_official, None
        asset = self.catalog.default_for(pending.pet_id, pending.form_id, trusted_only=True)
        if asset is None:
            pending.done(None)
        elif self._start_download(asset, None, automatic=True, done=pending.done, failed=pending.failed) is None:
            if pending.failed is not None:
                pending.failed()
            else:
                pending.done(None)

    def _start_download(
        self, asset: WallpaperAsset, destination: Path | None, *, legacy: bool = False,
        failed: Callable[[], None] | None = None,
        notify_pet: bool = False, automatic: bool = False, done: Callable[[VerifiedWallpaper | None], None] | None = None,
    ) -> str | None:
        catalog = self.catalog
        if self._stopped or self.download_busy or self.storage_switch_in_progress():
            return None
        if destination is None and catalog is None:
            return None
        if not legacy and (not isinstance(asset.id, str) or not _IDENTIFIER.fullmatch(asset.id)
                           or not _valid_download_metadata(asset)):
            return None
        if automatic and (catalog is None or not catalog.is_trusted(asset)):
            return None
        if destination is not None:
            destination = Path(destination)
            if not legacy and destination.suffix.lower() not in _IMAGE_EXTENSIONS[asset.mime_type]:
                destination = destination.with_suffix(asset.extension)
        if not automatic:
            self.cancel_official()
        if self._active is not None or self._stopped or (automatic and self._retiring):
            return None
        request = self._active = _DownloadRequest(
            uuid4().hex, asset, destination, threading.Event(), legacy, notify_pet, automatic, failed, done,
        )
        self._active_pet_id = asset.pet_id
        self._bytes_downloaded = 0
        self._bytes_total = asset.size_bytes
        self._message = f"正在下载 {asset.title}（{asset.resolution} 无损原图）…"

        def report_progress(done: int, total: int) -> None:
            self._emit_from_worker(self._progressRelay, request.id, done, total)

        def worker() -> None:
            saved_path, error_message, cancelled = "", "", False
            committed_path: Path | None = None

            def record_commit(path: Path) -> None:
                nonlocal committed_path
                committed_path = path

            try:
                saved_path = str(self._download(request, catalog, report_progress, record_commit))
            except DownloadCancelledError:
                cancelled = True
            except Exception as error:
                if committed_path is None:
                    self._logger.warning("Wallpaper download failed for %s: %s", asset.id or asset.pet_id, error)
                    error_message = str(error) or type(error).__name__
                else:
                    self._logger.warning("Wallpaper saved, but download cleanup failed for %s: %s",
                                         asset.id or asset.pet_id, error)
            if committed_path is not None:
                saved_path = str(committed_path)
            self._emit_from_worker(self._doneRelay, request.id, saved_path, error_message, cancelled)

        self._worker = threading.Thread(target=worker, name=f"wallpaper-dl-{asset.pet_id}", daemon=True)
        try:
            self._worker.start()
        except RuntimeError as error:
            self._worker = None
            self._doneRelay.emit(request.id, "", str(error), False)
        self.stateChanged.emit()
        return request.id

    def _emit_from_worker(self, signal, *args) -> None:
        if not self._stopped:
            try:
                signal.emit(*args)
            except RuntimeError:
                # The QObject parent may have been destroyed while I/O unwound.
                pass

    def _download(
        self, request: _DownloadRequest, catalog: WallpaperCatalog | None,
        report_progress: Callable[[int, int], None], on_commit: Callable[[Path], None],
    ) -> Path:
        asset, destination, cancel_event = request.asset, request.destination, request.cancel_event
        if catalog is not None:
            cache_root = catalog.storage_root / "wallpapers"
            if destination is not None and destination.absolute().is_relative_to(cache_root):
                raise ValueError("另存路径不能位于受管壁纸缓存目录内。")
        cache_path = None
        if catalog is not None and not request.legacy:
            try:
                cache_path = catalog.object_path(asset)
            except (OSError, ValueError):
                if destination is None:
                    raise
        if cache_path is not None:
            if _cached_object_is_valid(cache_path, asset, cancel_event):
                if destination is None:
                    return cache_path
                with cache_path.open("rb") as source:
                    return _save_wallpaper(source, asset, destination, on_progress=report_progress,
                                           cancel_event=cancel_event, verify_image=False, on_commit=on_commit)
            if destination is None:
                destination = cache_path
        assert destination is not None
        return download_wallpaper(
            asset, destination, server_url=catalog.server_url if catalog is not None else self._server_url,
            on_progress=report_progress, opener=self._opener or (catalog._opener if catalog is not None else None),
            cancel_event=cancel_event, _legacy=request.legacy, _on_commit=on_commit,
        )

    def cancel_download(self) -> None:
        if (cancel_event := self._cancel_event) is not None:
            cancel_event.set()

    @Slot(str, int, int)
    def _on_progress(self, request_id: str, done: int, total: int) -> None:
        request = self._active
        if self._stopped or request is None or request.id != request_id or request.cancel_event.is_set():
            return
        self._bytes_downloaded = done
        self._bytes_total = total
        asset = request.asset
        title = asset.title
        if (percent := self.progress_percent) is None:
            self._message = f"正在下载 {title}… {format_size(done)}"
        else:
            self._message = f"正在下载 {title}… {percent}%（{format_size(done)} / {format_size(total)}）"
        self.progress_pet_id = asset.pet_id
        self.progress_asset_id = asset.id
        self.progress_request_id = request_id
        try:
            self.stateChanged.emit()
            if not self._stopped and not request.legacy:
                self.assetProgress.emit(asset.id, request_id, done, total)
        finally:
            self.progress_pet_id = None
            self.progress_asset_id = self.progress_request_id = None

    @Slot(str, str, str, bool)
    def _on_done(self, request_id: str, saved_path: str, error_message: str, cancelled: bool = False) -> None:
        if self._retiring.pop(request_id, None) is not None:
            self.stateChanged.emit()
            self._start_pending_official()
            return
        request = self._active
        if self._stopped or request is None or request.id != request_id:
            return
        self._worker = None
        self._active = None
        self._active_pet_id = None
        self._bytes_downloaded = self._bytes_total = 0
        asset = request.asset
        # A successful export has already crossed os.replace(). A late cancel
        # may revoke the follow-up desktop action, but cannot undo the file.
        committed = request.destination is not None and bool(saved_path) and not error_message
        cancel_requested = cancelled or request.cancel_event.is_set()
        cancelled = not committed and cancel_requested
        if cancelled:
            self._message = "已取消壁纸下载。"
        elif error_message:
            self._message = f"壁纸下载失败：{error_message}"
        else:
            self._message = f"{asset.title}已无损保存至：{saved_path}"
        self.stateChanged.emit()
        if self._stopped:
            return
        if error_message and not cancelled and request.failed is not None:
            request.failed()
        elif request.done is not None:
            allowed = not cancel_requested and not error_message and not request.cancel_event.is_set()
            request.done(VerifiedWallpaper(Path(saved_path), asset.sha256) if allowed else None)
        if self._stopped:
            return
        if request.notify_pet:
            if not cancelled:
                if error_message:
                    self.failed.emit(asset.pet_id, error_message)
                else:
                    self.completed.emit(asset.pet_id, saved_path)
        if cancelled:
            self.assetCancelled.emit(asset.id, request_id)
        elif error_message:
            self.assetFailed.emit(asset.id, request_id, error_message)
        else:
            self.assetCompleted.emit(asset.id, request_id, saved_path)
        if not self._stopped and not cancelled and not error_message and request.destination is not None:
            self.exportCompleted.emit(asset.id, request_id, saved_path)
        self._start_pending_official()

    def shutdown(self, *, deadline: float | None = None) -> bool:
        if deadline is None:
            deadline = monotonic() + 1.0
        if not self._stopped:
            self._stopped = True
            self.cancel_download()
            if self._catalog_cancel is not None:
                self._catalog_cancel.set()
        drained = True
        for worker in (self._worker, self._catalog_worker, *self._retiring.values()):
            if worker is not None and worker.is_alive():
                # A socket read can outlast shutdown. The worker will clean up afterward.
                worker.join(timeout=max(0.0, deadline - monotonic()))
                drained &= not worker.is_alive()
        if drained:
            self._worker = self._catalog_worker = None
            self._retiring.clear()
        self._catalog_cancel = None
        self._active = self._pending_official = None
        self._active_pet_id = None
        self._bytes_downloaded = self._bytes_total = 0
        self.progress_pet_id = None
        self.progress_asset_id = self.progress_request_id = None
        return drained
