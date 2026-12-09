"""Direct lossless 4K character wallpaper downloads from the companion server."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from dataclasses import dataclass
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

from PySide6.QtCore import QObject, Qt, Signal

from ._pack_archive_io import (
    checked_directory, contained_path, open_http, stream_download, throttled_download_progress,
    validate_http_url,
)
from .product import PRODUCT_VERSION, resolve_server_url
from .update_service import DownloadCancelledError, format_size

_LOGGER = logging.getLogger(__name__)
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
    base = validate_http_url(resolve_server_url(server_url), pack_name="原画壁纸").rstrip("/")
    return validate_http_url(f"{base}/downloads/wallpapers/{asset.filename}", pack_name="原画壁纸")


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
    cancel_event: threading.Event | None = None,
) -> Path:
    """Stream lossless original wallpaper bytes directly from the server with SHA-256 verification."""
    url = wallpaper_download_url(asset, server_url)
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/octet-stream", "User-Agent": f"DesktopCompanion/{PRODUCT_VERSION}"},
    )
    destination = Path(destination)
    target = contained_path(destination.parent, destination.name)
    checked_directory(target.parent, create=True)
    report_progress = throttled_download_progress(on_progress)

    def check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消下载。")

    tmp_path: Path | None = None
    try:
        check_cancelled()
        report_progress(0, asset.size_bytes)
        with (opener or open_http)(request, timeout=timeout) as response, tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=".wallpaper-", suffix=".tmp", delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            downloaded, actual_sha = stream_download(
                response, tmp_file, max_bytes=_MAX_WALLPAPER_BYTES, expected_size=asset.size_bytes,
                progress_cb=report_progress, check_cancelled=check_cancelled,
                disk_path=target.parent, label="原画壁纸", error_type=RuntimeError,
            )

        if downloaded <= 0:
            raise RuntimeError("服务器返回了空的壁纸文件")
        if asset.sha256 and not hmac.compare_digest(actual_sha, asset.sha256.lower()):
            raise RuntimeError("壁纸校验失败（SHA-256 不一致），请重试下载")
        check_cancelled()
        os.replace(tmp_path, contained_path(target.parent, target.name))
        tmp_path = None
        report_progress(downloaded, downloaded)
        return destination
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"服务器返回 HTTP {error.code}，请稍后再试") from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"无法连接壁纸服务器：{error.reason}") from error
    finally:
        if tmp_path is not None:
            try:
                contained_path(tmp_path.parent, tmp_path.name).unlink(missing_ok=True)
            except (OSError, ValueError) as error:
                _LOGGER.warning("Could not remove wallpaper temporary file %s: %s", tmp_path, error)


class WallpaperDownloadController(QObject):
    """Non-blocking Qt controller for downloading lossless 4K wallpapers."""

    stateChanged = Signal()
    completed = Signal(str, str)  # pet_id, saved_path
    failed = Signal(str, str)  # pet_id, error_message
    _progressRelay = Signal(str, int, int)
    _doneRelay = Signal(str, str, str, bool)  # pet_id, saved_path, error_message, cancelled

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
        self.storage_switch_in_progress: Callable[[], bool] = lambda: False
        self._active_pet_id: str | None = None
        self._bytes_downloaded = 0
        self._bytes_total = 0
        self._message = ""
        self._worker: threading.Thread | None = None
        self._cancel_event: threading.Event | None = None
        self._stopped = False
        self.progress_pet_id: str | None = None
        self._progressRelay.connect(self._on_progress, Qt.ConnectionType.QueuedConnection)
        self._doneRelay.connect(self._on_done, Qt.ConnectionType.QueuedConnection)

    @property
    def busy(self) -> bool:
        return self._active_pet_id is not None

    @property
    def active_pet_id(self) -> str | None:
        return self._active_pet_id

    @property
    def message(self) -> str:
        return self._message

    @property
    def progress_percent(self) -> int | None:
        if self._bytes_total <= 0:
            return None
        return min(100, self._bytes_downloaded * 100 // self._bytes_total)

    def start_download(self, pet_id: str, destination: Path) -> bool:
        asset = wallpaper_for_pet(pet_id)
        if self._stopped or asset is None or self.busy or self.storage_switch_in_progress():
            return False
        cancel_event = self._cancel_event = threading.Event()
        self._active_pet_id = pet_id
        self._bytes_downloaded = 0
        self._bytes_total = asset.size_bytes
        self._message = f"正在下载 {asset.title}（{asset.resolution} 无损原图）…"
        self.stateChanged.emit()
        if self._stopped:
            return False

        def report_progress(done: int, total: int) -> None:
            if not self._stopped:
                self._progressRelay.emit(pet_id, done, total)

        def worker() -> None:
            saved_path, error_message, cancelled = "", "", False
            try:
                saved = download_wallpaper(
                    asset,
                    destination,
                    server_url=self._server_url,
                    on_progress=report_progress,
                    opener=self._opener,
                    cancel_event=cancel_event,
                )
                saved_path = str(saved)
            except DownloadCancelledError:
                cancelled = True
            except Exception as error:
                self._logger.warning("Wallpaper download failed for %s: %s", pet_id, error)
                error_message = str(error) or type(error).__name__
            if not self._stopped:
                self._doneRelay.emit(pet_id, saved_path, error_message, cancelled)

        self._worker = threading.Thread(target=worker, name=f"wallpaper-dl-{pet_id}", daemon=True)
        try:
            self._worker.start()
        except RuntimeError as error:
            self._on_done(pet_id, "", str(error))
            return False
        return True

    def cancel_download(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()

    def _on_progress(self, pet_id: str, done: int, total: int) -> None:
        if self._stopped or self._active_pet_id != pet_id:
            return
        self._bytes_downloaded = done
        self._bytes_total = total
        asset = wallpaper_for_pet(pet_id)
        title = asset.title if asset else "原画壁纸"
        if (percent := self.progress_percent) is None:
            self._message = f"正在下载 {title}… {format_size(done)}"
        else:
            self._message = f"正在下载 {title}… {percent}%（{format_size(done)} / {format_size(total)}）"
        self.progress_pet_id = pet_id
        try:
            self.stateChanged.emit()
        finally:
            self.progress_pet_id = None

    def _on_done(self, pet_id: str, saved_path: str, error_message: str, cancelled: bool = False) -> None:
        if self._stopped or self._active_pet_id != pet_id:
            return
        self._worker = None
        self._cancel_event = None
        self._active_pet_id = None
        self._bytes_downloaded = 0
        self._bytes_total = 0
        if cancelled:
            self._message = "已取消壁纸下载。"
            self.stateChanged.emit()
        elif error_message:
            self._message = f"壁纸下载失败：{error_message}"
            self.stateChanged.emit()
            if not self._stopped:
                self.failed.emit(pet_id, error_message)
        else:
            asset = wallpaper_for_pet(pet_id)
            title = asset.title if asset else "原画壁纸"
            self._message = f"{title}已无损保存至：{saved_path}"
            self.stateChanged.emit()
            if not self._stopped:
                self.completed.emit(pet_id, saved_path)

    def shutdown(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.cancel_download()
        if self._worker is not None:
            # A socket read can outlast shutdown. The worker cleans up once the read returns.
            self._worker.join(timeout=1.0)
        self._worker = None
        self._cancel_event = None
        self._active_pet_id = None
        self._bytes_downloaded = self._bytes_total = 0
        self.progress_pet_id = None
