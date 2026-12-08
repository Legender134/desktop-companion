"""Direct lossless 4K character wallpaper downloads from the companion server."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from dataclasses import dataclass
import hashlib
import hmac
import logging
import os
from pathlib import Path
import sys
import tempfile
import threading
from typing import Any
import urllib.error
import urllib.request

from PySide6.QtCore import QObject, Signal

from .hd_pack_service import _validate_http_url
from .product import PRODUCT_VERSION, resolve_server_url
from .update_service import format_size

_LOGGER = logging.getLogger(__name__)
_STREAM_CHUNK_BYTES = 64 * 1024
_MAX_WALLPAPER_BYTES = 64 * 1024 * 1024  # 64 MiB lossless cap


@dataclass(frozen=True, slots=True)
class WallpaperAsset:
    pet_id: str
    filename: str
    default_save_name: str
    title: str
    resolution: str
    size_bytes: int
    sha256: str


PET_WALLPAPERS: dict[str, WallpaperAsset] = {
    "songyu": WallpaperAsset(
        pet_id="songyu",
        filename="songyu_wallpaper_4k.png",
        default_save_name="宋玉_4K原画壁纸.png",
        title="宋玉 4K 原画壁纸",
        resolution="3840×2160",
        size_bytes=9_100_329,
        sha256="590747789d5d20f60da63be80d7f185ff46905c61b36c2bdb2fc1d5905de0b76",
    ),
}


def wallpaper_for_pet(pet_id: str) -> WallpaperAsset | None:
    return PET_WALLPAPERS.get(pet_id)


def wallpaper_download_url(asset: WallpaperAsset, server_url: str | None = None) -> str:
    base = _validate_http_url(resolve_server_url(server_url), pack_name="原画壁纸").rstrip("/")
    return f"{base}/downloads/wallpapers/{asset.filename}"


def apply_windows_desktop_wallpaper(image_path: Path) -> bool:
    """Set the saved lossless PNG as the current Windows desktop wallpaper."""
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


def download_wallpaper(
    asset: WallpaperAsset,
    destination: Path,
    *,
    server_url: str | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    opener: Callable[..., Any] | None = None,
    timeout: float = 60,
) -> Path:
    """Stream lossless original wallpaper bytes directly from the server with SHA-256 verification."""
    url = wallpaper_download_url(asset, server_url)
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/octet-stream", "User-Agent": f"DesktopCompanion/{PRODUCT_VERSION}"},
    )
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    hasher = hashlib.sha256()
    downloaded = 0
    try:
        with (opener or urllib.request.urlopen)(request, timeout=timeout) as response:
            raw_len = response.headers.get("Content-Length", "") if hasattr(response, "headers") else ""
            try:
                expected_total = int(raw_len) if str(raw_len).strip().isdigit() else asset.size_bytes
            except (TypeError, ValueError):
                expected_total = asset.size_bytes
            if expected_total > _MAX_WALLPAPER_BYTES:
                raise RuntimeError("服务器返回的壁纸文件超出大小限制")

            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=destination.parent,
                prefix=".wallpaper-",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                while True:
                    chunk = response.read(_STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > _MAX_WALLPAPER_BYTES:
                        raise RuntimeError("壁纸下载体积异常超出上限")
                    tmp_file.write(chunk)
                    hasher.update(chunk)
                    if on_progress is not None:
                        on_progress(downloaded, max(expected_total, downloaded))

        if downloaded <= 0:
            raise RuntimeError("服务器返回了空的壁纸文件")
        actual_sha = hasher.hexdigest().lower()
        if asset.sha256 and not hmac.compare_digest(actual_sha, asset.sha256.lower()):
            raise RuntimeError("壁纸校验失败（SHA-256 不一致），请重试下载")
        assert tmp_path is not None
        os.replace(tmp_path, destination)
        tmp_path = None
        return destination
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"服务器返回 HTTP {error.code}，请稍后再试") from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"无法连接壁纸服务器：{error.reason}") from error
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


class WallpaperDownloadController(QObject):
    """Non-blocking Qt controller for downloading lossless 4K wallpapers."""

    stateChanged = Signal()
    completed = Signal(str, str)  # pet_id, saved_path
    failed = Signal(str, str)  # pet_id, error_message
    _progressRelay = Signal(str, int, int)
    _doneRelay = Signal(str, str, str)  # pet_id, saved_path, error_message

    def __init__(
        self,
        *,
        server_url: str | None = None,
        logger: logging.Logger | None = None,
        parent: QObject | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        super().__init__(parent)
        self._server_url = server_url
        self._logger = logger or _LOGGER
        self._opener = opener
        self._active_pet_id: str | None = None
        self._bytes_downloaded = 0
        self._bytes_total = 0
        self._message = ""
        self._progressRelay.connect(self._on_progress)
        self._doneRelay.connect(self._on_done)

    @property
    def busy(self) -> bool:
        return self._active_pet_id is not None

    @property
    def active_pet_id(self) -> str | None:
        return self._active_pet_id

    @property
    def message(self) -> str:
        return self._message

    def start_download(self, pet_id: str, destination: Path) -> bool:
        asset = wallpaper_for_pet(pet_id)
        if asset is None or self._active_pet_id is not None:
            return False
        self._active_pet_id = pet_id
        self._bytes_downloaded = 0
        self._bytes_total = asset.size_bytes
        self._message = f"正在下载 {asset.title}（{asset.resolution} 无损原图）…"
        self.stateChanged.emit()

        def worker() -> None:
            try:
                saved = download_wallpaper(
                    asset,
                    destination,
                    server_url=self._server_url,
                    on_progress=lambda done, total: self._progressRelay.emit(pet_id, done, total),
                    opener=self._opener,
                )
            except Exception as error:
                self._logger.warning("Wallpaper download failed for %s: %s", pet_id, error)
                self._doneRelay.emit(pet_id, "", str(error))
                return
            self._doneRelay.emit(pet_id, str(saved), "")

        threading.Thread(target=worker, name=f"wallpaper-dl-{pet_id}", daemon=True).start()
        return True

    def _on_progress(self, pet_id: str, done: int, total: int) -> None:
        if self._active_pet_id != pet_id:
            return
        self._bytes_downloaded = done
        self._bytes_total = total
        asset = wallpaper_for_pet(pet_id)
        pct = min(100, int(done * 100 / max(1, total)))
        title = asset.title if asset else "原画壁纸"
        self._message = f"正在下载 {title}… {pct}%（{format_size(done)} / {format_size(total)}）"
        self.stateChanged.emit()

    def _on_done(self, pet_id: str, saved_path: str, error_message: str) -> None:
        self._active_pet_id = None
        self._bytes_downloaded = 0
        self._bytes_total = 0
        if error_message:
            self._message = f"壁纸下载失败：{error_message}"
            self.stateChanged.emit()
            self.failed.emit(pet_id, error_message)
        else:
            asset = wallpaper_for_pet(pet_id)
            title = asset.title if asset else "原画壁纸"
            self._message = f"{title}已无损保存至：{saved_path}"
            self.stateChanged.emit()
            self.completed.emit(pet_id, saved_path)
