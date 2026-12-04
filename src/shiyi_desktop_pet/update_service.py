"""Auto-update checking, SHA-256 verified downloading, and installer launch."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
import hashlib
import hmac
import json
import logging
from pathlib import Path
import re
import subprocess
import sys
import threading
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from PySide6.QtCore import QObject, Qt, Signal

from .product import PRODUCT_VERSION, resolve_server_url


_LOGGER = logging.getLogger(__name__)
_VERSION_PART_RE = re.compile(r"\d+")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DOWNLOAD_CHUNK_BYTES = 64 * 1024


def parse_version(raw: str) -> tuple[int, ...]:
    """Extract numeric semantic version segments for reliable ordering."""
    cleaned = (raw or "").strip().lstrip("vV")
    core = cleaned.split("-", 1)[0].split("+", 1)[0]
    parts = [int(match) for match in _VERSION_PART_RE.findall(core)]
    return tuple(parts) if parts else (0,)


def is_newer_version(latest: str, current: str) -> bool:
    """Return True when ``latest`` is strictly newer than ``current``."""
    a = list(parse_version(latest))
    b = list(parse_version(current))
    width = max(len(a), len(b))
    a.extend([0] * (width - len(a)))
    b.extend([0] * (width - len(b)))
    return tuple(a) > tuple(b)


def safe_installer_filename(filename: str, fallback_version: str) -> str:
    cleaned = Path((filename or "").strip()).name
    if cleaned and _SAFE_NAME_RE.match(cleaned):
        return cleaned
    safe_ver = re.sub(r"[^A-Za-z0-9._-]", "_", (fallback_version or "latest").strip()) or "latest"
    return f"DesktopCompanion-Setup-{safe_ver}.exe"


def _validate_http_url(url: str) -> str:
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("无效的下载地址，仅支持 http/https 协议。")
    return parsed.geturl()


def format_size(num_bytes: int) -> str:
    if num_bytes <= 0:
        return ""
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


@dataclass(frozen=True, slots=True)
class ReleaseManifest:
    version: str
    published_at: str = ""
    mandatory: bool = False
    min_supported_version: str = ""
    notes: str = ""
    download_url: str = ""
    sha256: str = ""
    size_bytes: int = 0
    filename: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any], server_url: str = "") -> ReleaseManifest:
        version = str(data.get("version", "") or "").strip()
        if not version:
            raise ValueError("服务器返回的更新清单缺少版本号。")
        download_url = str(data.get("download_url", "") or "").strip()
        if download_url.startswith("/") and server_url:
            download_url = f"{server_url.rstrip('/')}{download_url}"
        try:
            size_bytes = max(0, int(data.get("size_bytes", 0) or 0))
        except (TypeError, ValueError):
            size_bytes = 0
        return cls(
            version=version,
            published_at=str(data.get("published_at", "") or "").strip(),
            mandatory=bool(data.get("mandatory", False)),
            min_supported_version=str(data.get("min_supported_version", "") or "").strip(),
            notes=str(data.get("notes", "") or "").strip(),
            download_url=download_url,
            sha256=str(data.get("sha256", "") or "").strip().lower(),
            size_bytes=size_bytes,
            filename=str(data.get("filename", "") or "").strip(),
        )


@dataclass(frozen=True, slots=True)
class UpdateSnapshot:
    phase: str = "idle"  # idle | checking | up_to_date | available | downloading | ready | error
    current_version: str = PRODUCT_VERSION
    release: ReleaseManifest | None = None
    downloaded_path: Path | None = None
    bytes_downloaded: int = 0
    bytes_total: int = 0
    message: str = ""
    checked_at: str = ""
    silent_error: bool = False


class DownloadCancelledError(Exception):
    """Raised when the user cancels an active update download."""


def fetch_latest_manifest(
    server_url: str,
    *,
    timeout: float = 10.0,
    opener: Callable[..., Any] | None = None,
) -> ReleaseManifest:
    base = _validate_http_url(server_url).rstrip("/")
    url = f"{base}/api/v1/update/latest"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": f"DesktopCompanion/{PRODUCT_VERSION}",
        },
        method="GET",
    )
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(request, timeout=timeout) as response:
            raw = response.read(256 * 1024)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"更新服务器响应异常（HTTP {error.code}）。") from error
    except urllib.error.URLError as error:
        raise RuntimeError("无法连接到更新服务器，请检查网络连接。") from error
    except TimeoutError as error:
        raise RuntimeError("连接更新服务器超时，请稍后重试。") from error
    except OSError as error:
        raise RuntimeError(f"网络请求失败：{error}") from error

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise RuntimeError("更新服务器返回了无法解析的数据。") from error
    if not isinstance(data, dict):
        raise RuntimeError("更新清单格式无效。")
    return ReleaseManifest.from_dict(data, server_url=base)


def download_and_verify_installer(
    release: ReleaseManifest,
    target_dir: Path,
    *,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
    timeout: float = 30.0,
    opener: Callable[..., Any] | None = None,
) -> Path:
    url = _validate_http_url(release.download_url)
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    filename = safe_installer_filename(release.filename, release.version)
    final_path = target_dir / filename
    part_path = target_dir / f"{filename}.part"

    request = urllib.request.Request(
        url,
        headers={"User-Agent": f"DesktopCompanion/{PRODUCT_VERSION}"},
        method="GET",
    )
    open_fn = opener or urllib.request.urlopen
    hasher = hashlib.sha256()
    downloaded = 0
    total = release.size_bytes

    try:
        with open_fn(request, timeout=timeout) as response:
            header_len = response.headers.get("Content-Length") if hasattr(response, "headers") else None
            if header_len and str(header_len).isdigit():
                total = int(header_len)
            with part_path.open("wb") as output:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelledError("已取消下载。")
                    chunk = response.read(_DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    output.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)
                    if progress_cb is not None:
                        progress_cb(downloaded, total)
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消下载。")
        if downloaded <= 0:
            raise RuntimeError("下载的安装包为空。")
        if release.sha256:
            actual = hasher.hexdigest().lower()
            if not hmac.compare_digest(actual, release.sha256.lower()):
                raise ValueError("安装包完整性校验失败（SHA-256 不匹配），已自动清理。")
        part_path.replace(final_path)
        return final_path
    except BaseException:
        part_path.unlink(missing_ok=True)
        raise


def launch_installer(installer_path: Path) -> None:
    path = Path(installer_path)
    if not path.is_file():
        raise FileNotFoundError("找不到已下载的安装包文件。")
    if sys.platform == "win32" and path.suffix.lower() != ".exe":
        raise ValueError("仅支持运行 .exe 安装程序。")
    subprocess.Popen([str(path)], close_fds=True)


class UpdateController(QObject):
    """Non-blocking Qt controller for update checks, downloads, and installer launch."""

    stateChanged = Signal()
    updateAvailable = Signal(object)

    _checkFinished = Signal(bool, object, str, bool)  # ok, manifest, error, silent
    _downloadProgress = Signal(int, int)  # downloaded, total
    _downloadFinished = Signal(bool, object, str, bool)  # ok, path, error, cancelled

    def __init__(
        self,
        *,
        server_url: str | None = None,
        current_version: str = PRODUCT_VERSION,
        updates_dir: Path | None = None,
        manifest_fetcher: Callable[[str], ReleaseManifest] | None = None,
        downloader: Callable[..., Path] | None = None,
        installer_launcher: Callable[[Path], None] | None = None,
        logger: logging.Logger | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.server_url = resolve_server_url(server_url)
        self.current_version = current_version
        self.updates_dir = Path(updates_dir) if updates_dir is not None else Path.cwd() / "updates"
        self._fetch_manifest = manifest_fetcher or fetch_latest_manifest
        self._download_installer = downloader or download_and_verify_installer
        self._launch_installer = installer_launcher or launch_installer
        self._logger = logger or _LOGGER
        self._snapshot = UpdateSnapshot(current_version=current_version)
        self._checking = False
        self._downloading = False
        self._stopped = False
        self._cancel_event = threading.Event()
        self._notified_versions: set[str] = set()

        self._checkFinished.connect(self._on_check_finished, Qt.ConnectionType.QueuedConnection)
        self._downloadProgress.connect(self._on_download_progress, Qt.ConnectionType.QueuedConnection)
        self._downloadFinished.connect(self._on_download_finished, Qt.ConnectionType.QueuedConnection)

    @property
    def snapshot(self) -> UpdateSnapshot:
        return self._snapshot

    @property
    def has_update(self) -> bool:
        return self._snapshot.phase in {"available", "downloading", "ready"} and self._snapshot.release is not None

    def _set_snapshot(self, snapshot: UpdateSnapshot) -> None:
        self._snapshot = snapshot
        self.stateChanged.emit()

    def check_for_updates(self, *, silent: bool = False) -> bool:
        if self._stopped or self._checking or self._downloading:
            return False
        self._checking = True
        if not silent:
            self._set_snapshot(
                replace(
                    self._snapshot,
                    phase="checking",
                    message="正在连接杭州服务器检查更新…",
                    silent_error=False,
                )
            )
        worker = threading.Thread(
            target=self._run_check,
            args=(silent,),
            name="DesktopCompanionUpdateCheck",
            daemon=True,
        )
        worker.start()
        return True

    def _run_check(self, silent: bool) -> None:
        try:
            manifest = self._fetch_manifest(self.server_url)
        except Exception as error:
            if not self._stopped:
                self._checkFinished.emit(False, None, str(error), silent)
            return
        if not self._stopped:
            self._checkFinished.emit(True, manifest, "", silent)

    def _on_check_finished(self, ok: bool, manifest: object, error: str, silent: bool) -> None:
        self._checking = False
        if self._stopped:
            return
        checked_at = datetime.now().strftime("%H:%M:%S")
        if not ok or not isinstance(manifest, ReleaseManifest):
            self._logger.warning("Update check failed: %s", error)
            if silent:
                if self._snapshot.phase == "checking":
                    self._set_snapshot(replace(self._snapshot, phase="idle", message="", silent_error=True))
                return
            self._set_snapshot(
                replace(
                    self._snapshot,
                    phase="error",
                    message=error or "检查更新失败，请稍后重试。",
                    checked_at=checked_at,
                    silent_error=False,
                )
            )
            return

        if is_newer_version(manifest.version, self.current_version):
            cached = self._existing_verified_installer(manifest)
            phase = "ready" if cached is not None else "available"
            message = (
                f"新版本 v{manifest.version} 安装包已就绪，点击即可安装升级。"
                if cached is not None
                else f"发现新版本 v{manifest.version}。"
            )
            self._set_snapshot(
                UpdateSnapshot(
                    phase=phase,
                    current_version=self.current_version,
                    release=manifest,
                    downloaded_path=cached,
                    bytes_downloaded=cached.stat().st_size if cached is not None else 0,
                    bytes_total=manifest.size_bytes,
                    message=message,
                    checked_at=checked_at,
                )
            )
            if manifest.version not in self._notified_versions:
                self._notified_versions.add(manifest.version)
                self.updateAvailable.emit(manifest)
            return

        self._set_snapshot(
            UpdateSnapshot(
                phase="up_to_date",
                current_version=self.current_version,
                release=manifest,
                message=f"当前已是最新版本 v{self.current_version}。",
                checked_at=checked_at,
            )
        )

    def _existing_verified_installer(self, manifest: ReleaseManifest) -> Path | None:
        if not manifest.download_url:
            return None
        filename = safe_installer_filename(manifest.filename, manifest.version)
        candidate = self.updates_dir / filename
        if not candidate.is_file():
            return None
        if not manifest.sha256:
            return None
        try:
            hasher = hashlib.sha256()
            with candidate.open("rb") as handle:
                while chunk := handle.read(_DOWNLOAD_CHUNK_BYTES):
                    hasher.update(chunk)
            if hmac.compare_digest(hasher.hexdigest().lower(), manifest.sha256.lower()):
                return candidate
        except OSError:
            return None
        return None

    def download_update(self) -> bool:
        release = self._snapshot.release
        if self._stopped or self._downloading or release is None:
            return False
        if not release.download_url:
            self._set_snapshot(
                replace(
                    self._snapshot,
                    phase="error",
                    message="新版本尚未配置下载地址，请稍后再试。",
                )
            )
            return False
        self._downloading = True
        self._cancel_event = threading.Event()
        self._set_snapshot(
            replace(
                self._snapshot,
                phase="downloading",
                bytes_downloaded=0,
                bytes_total=release.size_bytes,
                message=f"正在下载 v{release.version} 安装包…",
            )
        )
        worker = threading.Thread(
            target=self._run_download,
            args=(release, self._cancel_event),
            name="DesktopCompanionUpdateDownload",
            daemon=True,
        )
        worker.start()
        return True

    def _run_download(self, release: ReleaseManifest, cancel_event: threading.Event) -> None:
        last_emitted = [-1]

        def on_progress(done: int, total: int) -> None:
            if self._stopped:
                return
            if done - last_emitted[0] >= 128 * 1024 or (total > 0 and done >= total):
                last_emitted[0] = done
                self._downloadProgress.emit(done, total)

        try:
            path = self._download_installer(
                release,
                self.updates_dir,
                progress_cb=on_progress,
                cancel_event=cancel_event,
            )
        except DownloadCancelledError as error:
            if not self._stopped:
                self._downloadFinished.emit(False, None, str(error), True)
            return
        except Exception as error:
            if not self._stopped:
                self._downloadFinished.emit(False, None, str(error), False)
            return
        if not self._stopped:
            self._downloadFinished.emit(True, path, "", False)

    def _on_download_progress(self, downloaded: int, total: int) -> None:
        if self._stopped or not self._downloading:
            return
        if total > 0:
            pct = min(100, int(downloaded * 100 / total))
            msg = f"正在下载安装包：{pct}%（{format_size(downloaded)} / {format_size(total)}）"
        else:
            msg = f"正在下载安装包：{format_size(downloaded)}"
        self._set_snapshot(
            replace(
                self._snapshot,
                phase="downloading",
                bytes_downloaded=downloaded,
                bytes_total=total,
                message=msg,
            )
        )

    def _on_download_finished(self, ok: bool, path: object, error: str, cancelled: bool) -> None:
        self._downloading = False
        if self._stopped:
            return
        release = self._snapshot.release
        if ok and isinstance(path, Path):
            size = path.stat().st_size if path.is_file() else self._snapshot.bytes_total
            self._set_snapshot(
                replace(
                    self._snapshot,
                    phase="ready",
                    downloaded_path=path,
                    bytes_downloaded=size,
                    bytes_total=size,
                    message=f"v{release.version if release else ''} 下载并校验通过，可以立即安装。",
                )
            )
            return
        if cancelled:
            self._set_snapshot(
                replace(
                    self._snapshot,
                    phase="available" if release is not None else "idle",
                    bytes_downloaded=0,
                    message="已取消下载。",
                )
            )
            return
        self._logger.warning("Update download failed: %s", error)
        self._set_snapshot(
            replace(
                self._snapshot,
                phase="error",
                message=error or "下载安装包失败，请稍后重试。",
            )
        )

    def cancel_download(self) -> None:
        if self._downloading:
            self._cancel_event.set()

    def install_downloaded(self) -> bool:
        path = self._snapshot.downloaded_path
        if path is None or not path.is_file():
            self._set_snapshot(
                replace(
                    self._snapshot,
                    phase="error",
                    message="安装包文件不存在，请重新下载。",
                )
            )
            return False
        try:
            self._launch_installer(path)
        except Exception as error:
            self._logger.exception("Failed to launch installer")
            self._set_snapshot(
                replace(
                    self._snapshot,
                    phase="error",
                    message=f"无法启动安装程序：{error}",
                )
            )
            return False
        self._set_snapshot(
            replace(
                self._snapshot,
                message="已启动安装程序，请按引导完成覆盖升级。",
            )
        )
        return True

    def shutdown(self) -> None:
        self._stopped = True
        self._cancel_event.set()
