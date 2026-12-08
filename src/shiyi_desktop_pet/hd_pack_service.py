"""Optional HD resource pack catalog, SHA-256 verified download, and local management."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
import hashlib
import hmac
import json
import logging
import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import stat
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from PySide6.QtCore import QObject, Qt, Signal, Slot

from ._pet_manifest import _load_manifest
from ._pet_pack_files import _MANIFEST_NAME, _read_manifest, is_valid_pet_id
from ._animation_atlas import _inspect_atlases
from .product import PRODUCT_VERSION, resolve_server_url
from .update_service import DownloadCancelledError, format_size


_LOGGER = logging.getLogger(__name__)
_DOWNLOAD_CHUNK_BYTES = 64 * 1024
_MAX_EXTRACTED_BYTES = 2 * 1024**3
_MAX_ZIP_ENTRIES = 2048
_RECEIPT_NAME = ".pack-receipt.json"
_MAX_RECEIPT_BYTES = 16 * 1024
_PACK_INSTALL_LOCK = threading.RLock()
_ACTIVE_PACK_DOWNLOADS: dict[Path, threading.Event] = {}


def _is_valid_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdefABCDEF" for character in value)
    )


def _read_receipt(pack_dir: Path | None) -> dict:
    """Read the digest from a regular, app-written pack receipt."""
    if pack_dir is None:
        return {}
    try:
        # Close the receipt before the installer can rename its directory on Windows.
        with _PACK_INSTALL_LOCK:
            pack_info = pack_dir.lstat()
            if (not stat.S_ISDIR(pack_info.st_mode)
                    or getattr(pack_info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return {}
            receipt = pack_dir / _RECEIPT_NAME
            info = receipt.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_RECEIPT_BYTES
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return {}
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            flags |= getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(receipt, flags), "rb") as file:
                if not (os.path.samestat(info, os.fstat(file.fileno()))
                        and os.path.samestat(pack_info, pack_dir.lstat())):
                    return {}
                raw = file.read(_MAX_RECEIPT_BYTES + 1)
        if len(raw) > _MAX_RECEIPT_BYTES:
            return {}
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return payload if isinstance(payload, dict) else {}


def installed_pack_size(pack_dir: Path | None) -> int:
    size = _read_receipt(pack_dir).get("installed_size_bytes")
    return size if type(size) is int and size >= 0 else 0


def read_installed_pack_sha256(pack_dir: Path | None) -> str:
    payload = _read_receipt(pack_dir)
    sha256 = payload.get("sha256") if isinstance(payload, dict) else None
    return sha256.lower() if _is_valid_sha256(sha256) else ""


def cleanup_previous_packs(root: Path) -> None:
    """Retire completed swaps only when a verified successor is still installed."""
    if root.is_symlink() or root.is_junction() or not root.is_dir():
        return
    with _PACK_INSTALL_LOCK:
        for backup in root.glob(".previous-*"):
            match = re.fullmatch(r"\.previous-([A-Za-z0-9][A-Za-z0-9_-]{0,63})-[a-z0-9_]{8}", backup.name)
            if not match or backup.is_symlink() or backup.is_junction() or not backup.is_dir():
                continue
            target = root / match[1]
            if (target.resolve() in _ACTIVE_PACK_DOWNLOADS or not (target / _MANIFEST_NAME).is_file()
                    or not read_installed_pack_sha256(target)):
                continue
            try:
                manifest_path, successor = _read_manifest(target)
                definition = _load_manifest(successor, manifest_path, is_bundled=False)
                if definition.pet_id != target.name:
                    continue
                _inspect_atlases(definition, definition.icon_atlas or definition.atlases[0].key)
                _, manifest = _read_manifest(backup)
                if manifest.get("id") == match[1]:
                    shutil.rmtree(backup)
            except (OSError, ValueError):
                _LOGGER.warning("Could not retire previous pack %s", backup)


def pack_has_update(pack_dir: Path | None, remote_sha256: str) -> bool:
    """Treat legacy installs without a receipt as eligible for an update."""
    if pack_dir is None or not _is_valid_sha256(remote_sha256):
        return False
    return read_installed_pack_sha256(pack_dir) != remote_sha256.strip().lower()


@dataclass(slots=True, eq=False)
class PackFileChange:
    directory: Path
    finished: threading.Event = field(default_factory=threading.Event)
    rolled_back: bool = False

    @property
    def blocks_playback(self) -> bool:
        return not self.finished.is_set() or not self.rolled_back


class PackFileAccess(QObject):
    """Close GUI-owned media before a worker renames its pack directory."""

    releaseRequested = Signal(object)
    changeFinished = Signal(object)
    _handoff = Signal(object, object, object)

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._handoff.connect(self._release_on_gui)

    @staticmethod
    @contextmanager
    def reading() -> Iterator[None]:
        """Keep pack paths stable while the registry scans and commits its selection."""
        with _PACK_INSTALL_LOCK:
            yield

    @Slot(object, object, object)
    def _release_on_gui(
        self, change: PackFileChange, ready: threading.Event, cancel: threading.Event | None,
    ) -> None:
        try:
            if cancel is None or not cancel.is_set():
                self.releaseRequested.emit(change)
        finally:
            ready.set()

    @contextmanager
    def changing(self, target: Path, cancel: threading.Event | None) -> Iterator[None]:
        change = PackFileChange(target.parent.resolve() / target.name)
        ready = threading.Event()
        try:
            # AutoConnection runs directly for a GUI removal and queues a worker handoff.
            # Wait outside the install lock so GUI cancellation/shutdown can always proceed.
            self._handoff.emit(change, ready, cancel)
            while not ready.wait(0.05):
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelledError("已取消安装。")
            yield
        except BaseException:
            change.rolled_back = True
            raise
        finally:
            change.finished.set()
            self.changeFinished.emit(change)


def _validate_http_url(url: str, *, pack_name: str = "高清资源包") -> str:
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"无效的{pack_name}下载地址。")
    return parsed.geturl()


def _claim_pack_download(target: Path, cancel: threading.Event) -> bool:
    key = target.parent.resolve() / target.name
    with _PACK_INSTALL_LOCK:
        if key in _ACTIVE_PACK_DOWNLOADS:
            return False
        _ACTIVE_PACK_DOWNLOADS[key] = cancel
        return True


def _release_pack_download(target: Path) -> None:
    key = target.parent.resolve() / target.name
    with _PACK_INSTALL_LOCK:
        _ACTIVE_PACK_DOWNLOADS.pop(key, None)


def _remove_pet_pack(
    target: Path, *, require_manifest: bool = False, file_access: PackFileAccess | None = None,
) -> bool:
    key = target.parent.resolve() / target.name
    access = file_access.changing(target, None) if file_access is not None else nullcontext()
    with access, _PACK_INSTALL_LOCK:
        active = _ACTIVE_PACK_DOWNLOADS.get(key)
        if active is not None:
            active.set()
        if target.is_symlink() or target.is_junction() or not target.is_dir():
            return False
        if require_manifest:
            manifest = target / _MANIFEST_NAME
            if manifest.is_symlink() or not manifest.is_file():
                return False
        shutil.rmtree(target)
        return True


@dataclass(frozen=True, slots=True)
class HdPackEntry:
    pet_id: str
    display_name: str
    version: str = "1.0.0"
    fps: int = 24
    resolution: str = ""
    pixel_ratio: float = 2.0
    description: str = ""
    filename: str = ""
    download_url: str = ""
    sha256: str = ""
    size_bytes: int = 0
    updated_at: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any], server_url: str = "") -> HdPackEntry:
        pet_id = str(data.get("pet_id", "") or "").strip()
        if not is_valid_pet_id(pet_id):
            raise ValueError(f"无效的宠物 ID：{pet_id}")
        download_url = str(data.get("download_url", "") or "").strip()
        if download_url.startswith("/") and server_url:
            download_url = f"{server_url.rstrip('/')}{download_url}"
        try:
            fps = max(1, int(data.get("fps", 24) or 24))
        except (TypeError, ValueError):
            fps = 24
        try:
            pixel_ratio = max(1.0, float(data.get("pixel_ratio", 2.0) or 2.0))
        except (TypeError, ValueError):
            pixel_ratio = 2.0
        try:
            size_bytes = max(0, int(data.get("size_bytes", 0) or 0))
        except (TypeError, ValueError):
            size_bytes = 0
        return cls(
            pet_id=pet_id,
            display_name=str(data.get("display_name", pet_id) or pet_id).strip(),
            version=str(data.get("version", "1.0.0") or "1.0.0").strip(),
            fps=fps,
            resolution=str(data.get("resolution", "") or "").strip(),
            pixel_ratio=pixel_ratio,
            description=str(data.get("description", "") or "").strip(),
            filename=str(data.get("filename", "") or "").strip(),
            download_url=download_url,
            sha256=str(data.get("sha256", "") or "").strip().lower(),
            size_bytes=size_bytes,
            updated_at=str(data.get("updated_at", "") or "").strip(),
        )


@dataclass(frozen=True, slots=True)
class HdPackTaskState:
    phase: str = "idle"  # idle | downloading | extracting | error
    bytes_downloaded: int = 0
    bytes_total: int = 0
    message: str = ""
    is_update: bool = False


def fetch_hd_pack_catalog(
    server_url: str,
    *,
    timeout: float = 10.0,
    opener: Callable[..., Any] | None = None,
) -> tuple[HdPackEntry, ...]:
    base = _validate_http_url(server_url).rstrip("/")
    url = f"{base}/api/v1/hd-packs"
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
            raw = response.read(512 * 1024)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"高清资源包服务器响应异常（HTTP {error.code}）。") from error
    except urllib.error.URLError as error:
        raise RuntimeError("无法连接到杭州高清资源包服务器，请检查网络连接。") from error
    except TimeoutError as error:
        raise RuntimeError("获取高清资源包列表超时，请稍后重试。") from error
    except OSError as error:
        raise RuntimeError(f"网络请求失败：{error}") from error

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise RuntimeError("服务器返回了无法解析的资源包列表。") from error
    raw_packs = data.get("packs") if isinstance(data, dict) else None
    if not isinstance(raw_packs, list):
        return ()
    entries: list[HdPackEntry] = []
    for item in raw_packs:
        if not isinstance(item, dict):
            continue
        try:
            entries.append(HdPackEntry.from_dict(item, server_url=base))
        except ValueError:
            continue
    return tuple(entries)


def _safe_extract_pet_zip(
    zip_path: Path, staging_dir: Path, pet_id: str, *, is_bundled: bool, pack_name: str,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Extract a pet ZIP into a fresh staging directory and validate its manifest."""
    pet_stage = staging_dir / pet_id
    pet_stage.mkdir()

    with zipfile.ZipFile(zip_path, "r") as zf:
        entries = zf.infolist()
        if len(entries) > _MAX_ZIP_ENTRIES or sum(entry.file_size for entry in entries) > _MAX_EXTRACTED_BYTES:
            raise ValueError(f"{pack_name} exceeds archive limits")
        extracted = 0
        infos = []
        for info in entries:
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消安装。")
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError(f"{pack_name}不允许包含符号链接。")
            name = info.filename.replace("\\", "/")
            parts = PurePosixPath(name).parts
            if not parts or name.startswith("/") or any(
                ":" in part or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
                for part in parts
            ):
                raise ValueError(f"{pack_name}包含非法路径：{info.filename}")
            if any(part.casefold() == _RECEIPT_NAME for part in parts):
                raise ValueError(f"{pack_name}不能包含安装收据：{info.filename}")
            if not info.is_dir():
                infos.append((info, name))
        if not infos:
            raise ValueError(f"{pack_name}压缩文件为空。")

        prefix = f"{pet_id}/"
        if not all(name.startswith(prefix) for _, name in infos):
            prefix = ""

        resolved_root = pet_stage.resolve()
        for info, name in infos:
            rel = name[len(prefix):]
            dest = (pet_stage / rel).resolve()
            try:
                dest.relative_to(resolved_root)
            except ValueError as error:
                raise ValueError(f"{pack_name}路径越界：{info.filename}") from error
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, dest.open("xb") as dst:
                for chunk in iter(lambda: src.read(_DOWNLOAD_CHUNK_BYTES), b""):
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelledError("已取消安装。")
                    extracted += len(chunk)
                    if extracted > _MAX_EXTRACTED_BYTES:
                        raise ValueError(f"{pack_name} exceeds extraction limit")
                    dst.write(chunk)

    manifest_path, manifest = _read_manifest(pet_stage)
    definition = _load_manifest(manifest, manifest_path, is_bundled=is_bundled)
    if definition.pet_id != pet_id:
        raise ValueError(f"资源包内宠物 ID（{definition.pet_id}）与目标（{pet_id}）不匹配。")
    _inspect_atlases(definition, definition.icon_atlas or definition.atlases[0].key)
    return pet_stage


def download_and_install_hd_pack(
    entry: HdPackEntry,
    hd_root: Path,
    *,
    progress_cb: Callable[[int, int], None] | None = None,
    phase_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    timeout: float = 45.0,
    opener: Callable[..., Any] | None = None,
    file_access: PackFileAccess | None = None,
) -> Path:
    return _download_and_install_pet_pack(
        entry.pet_id, entry.download_url, entry.sha256, entry.size_bytes, hd_root,
        is_bundled=True, pack_name="高清资源包",
        progress_cb=progress_cb, phase_cb=phase_cb, cancel_event=cancel_event,
        timeout=timeout, opener=opener, file_access=file_access,
    )


def _download_and_install_pet_pack(
    pet_id: str,
    download_url: str,
    sha256: str,
    size_bytes: int,
    target_root: Path,
    *,
    is_bundled: bool,
    pack_name: str,
    progress_cb: Callable[[int, int], None] | None,
    phase_cb: Callable[[str], None] | None,
    cancel_event: threading.Event | None,
    timeout: float,
    opener: Callable[..., Any] | None,
    file_access: PackFileAccess | None = None,
) -> Path:
    if not is_valid_pet_id(pet_id):
        raise ValueError(f"无效的宠物 ID：{pet_id}")
    if not _is_valid_sha256(sha256):
        raise ValueError(f"{pack_name}缺少有效的 SHA-256 校验值。")
    url = _validate_http_url(download_url, pack_name=pack_name)
    request = urllib.request.Request(
        url,
        headers={"User-Agent": f"DesktopCompanion/{PRODUCT_VERSION}"},
        method="GET",
    )
    open_fn = opener or urllib.request.urlopen
    hasher = hashlib.sha256()
    downloaded = 0
    total = size_bytes
    target_root = Path(target_root)
    tmp_dir = target_root / ".tmp"
    with _PACK_INSTALL_LOCK:
        tmp_dir.mkdir(parents=True, exist_ok=True)
        if tmp_dir.is_symlink() or tmp_dir.is_junction():
            raise ValueError(f"{pack_name}临时目录不能是链接。")
        staging_dir = Path(tempfile.mkdtemp(prefix=f"{pet_id}-", dir=tmp_dir))
    part_path = staging_dir / "pack.zip.part"
    target_dir = target_root / pet_id
    backup_dir = target_root / f".previous-{staging_dir.name}"

    try:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消下载。")
        with open_fn(request, timeout=timeout) as response:
            header_len = response.headers.get("Content-Length") if hasattr(response, "headers") else None
            if total <= 0 and header_len and header_len.isascii() and header_len.isdecimal():
                total = int(header_len)
            with part_path.open("wb") as output:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelledError("已取消下载。")
                    chunk = response.read(_DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > _MAX_EXTRACTED_BYTES:
                        raise ValueError(f"{pack_name}超过下载大小上限，已自动清理。")
                    if size_bytes > 0 and downloaded > size_bytes:
                        raise ValueError(f"{pack_name}大小校验失败，已自动清理。")
                    output.write(chunk)
                    hasher.update(chunk)
                    if progress_cb is not None:
                        progress_cb(downloaded, total)
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消下载。")
        if downloaded <= 0:
            raise RuntimeError(f"下载的{pack_name}为空。")
        if size_bytes > 0 and downloaded != size_bytes:
            raise ValueError(f"{pack_name}大小校验失败，已自动清理。")
        actual_zip_sha256 = hasher.hexdigest().lower()
        if not hmac.compare_digest(actual_zip_sha256, sha256.lower()):
            raise ValueError(f"{pack_name} SHA-256 校验失败，已自动清理。")

        if phase_cb is not None:
            phase_cb("extracting")
        contents_dir = staging_dir / "contents"
        contents_dir.mkdir()
        pet_stage = _safe_extract_pet_zip(
            part_path, contents_dir, pet_id, is_bundled=is_bundled, pack_name=pack_name,
            cancel_event=cancel_event,
        )
        installed_size = sum(path.stat().st_size for path in pet_stage.rglob("*") if path.is_file())
        with (pet_stage / _RECEIPT_NAME).open("x", encoding="utf-8") as receipt:
            json.dump({"sha256": actual_zip_sha256, "size_bytes": downloaded, "installed_size_bytes": installed_size}, receipt)

        access = (
            file_access.changing(target_dir, cancel_event)
            if file_access is not None and target_dir.is_dir() else nullcontext()
        )
        with access, _PACK_INSTALL_LOCK:
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消下载。")
            if target_dir.is_symlink() or target_dir.is_junction():
                raise ValueError(f"{pack_name}安装目录不能是链接。")
            if target_dir.exists():
                if not target_dir.is_dir():
                    raise ValueError(f"{pack_name}安装路径已被文件占用。")
                target_dir.replace(backup_dir)
            try:
                pet_stage.replace(target_dir)
            except BaseException:
                if backup_dir.exists():
                    backup_dir.replace(target_dir)
                raise
        # The previous pack survives outside .tmp if replacement and rollback both fail.
        shutil.rmtree(backup_dir, ignore_errors=True)
        return target_dir
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)
        with _PACK_INSTALL_LOCK:
            try:
                tmp_dir.rmdir()
            except OSError:
                pass


class HdPackController(QObject):
    """Non-blocking Qt controller for optional HD pet resource packs."""

    stateChanged = Signal()
    packInstalled = Signal(str)
    packRemoved = Signal(str)

    _catalogFinished = Signal(bool, object, str, bool)
    _taskProgress = Signal(str, object, object)
    _taskPhase = Signal(str, str)
    _taskFinished = Signal(str, bool, str, bool)

    def __init__(
        self,
        *,
        server_url: str | None = None,
        hd_root: Path | None = None,
        catalog_fetcher: Callable[[str], tuple[HdPackEntry, ...]] | None = None,
        installer: Callable[..., Path] | None = None,
        logger: logging.Logger | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.server_url = resolve_server_url(server_url)
        self.hd_root = Path(hd_root) if hd_root is not None else Path.cwd() / "hd-packs"
        cleanup_previous_packs(self.hd_root)
        self._fetch_catalog = catalog_fetcher or fetch_hd_pack_catalog
        self._install_pack = installer or download_and_install_hd_pack
        self.file_access: PackFileAccess | None = None
        self.entry_resolver: Callable[[HdPackEntry], HdPackEntry] | None = None
        self._logger = logger or _LOGGER

        self._catalog: tuple[HdPackEntry, ...] = ()
        self.catalog_received_ns = 0
        self._catalog_loading = False
        self._catalog_loaded = False
        self._catalog_error = ""
        self._tasks: dict[str, HdPackTaskState] = {}
        self._cancels: dict[str, threading.Event] = {}
        self.progress_pet_id: str | None = None
        self._stopped = False

        self._catalogFinished.connect(self._on_catalog_finished, Qt.ConnectionType.QueuedConnection)
        self._taskProgress.connect(self._on_task_progress, Qt.ConnectionType.QueuedConnection)
        self._taskPhase.connect(self._on_task_phase, Qt.ConnectionType.QueuedConnection)
        self._taskFinished.connect(self._on_task_finished, Qt.ConnectionType.QueuedConnection)

    @property
    def catalog(self) -> tuple[HdPackEntry, ...]:
        if self.entry_resolver is not None:
            return tuple(self.entry_resolver(entry) for entry in self._catalog)
        return self._catalog

    @property
    def catalog_loading(self) -> bool:
        return self._catalog_loading

    @property
    def catalog_loaded(self) -> bool:
        return self._catalog_loaded

    @property
    def catalog_error(self) -> str:
        return self._catalog_error

    @property
    def is_busy(self) -> bool:
        return bool(self._cancels)

    def set_hd_root(self, hd_root: Path) -> None:
        self.hd_root = Path(hd_root)
        cleanup_previous_packs(self.hd_root)
        self.stateChanged.emit()

    def raw_entry_for(self, pet_id: str) -> HdPackEntry | None:
        return next((item for item in self._catalog if item.pet_id == pet_id), None)

    def entry_for(self, pet_id: str) -> HdPackEntry | None:
        entry = self.raw_entry_for(pet_id)
        if entry is not None and self.entry_resolver is not None:
            return self.entry_resolver(entry)
        return entry

    def task_for(self, pet_id: str) -> HdPackTaskState:
        return self._tasks.get(pet_id, HdPackTaskState())

    def is_installed(self, pet_id: str) -> bool:
        if not is_valid_pet_id(pet_id):
            return False
        target = self.hd_root / pet_id
        manifest = target / _MANIFEST_NAME
        try:
            return not (target.is_symlink() or target.is_junction() or manifest.is_symlink()) and manifest.is_file()
        except OSError:
            return False

    def installed_sha256(self, pet_id: str) -> str:
        return read_installed_pack_sha256(self.hd_root / pet_id) if self.is_installed(pet_id) else ""

    def has_update(self, pet_id: str) -> bool:
        entry = self.entry_for(pet_id)
        return (
            entry is not None
            and self.is_installed(pet_id)
            and pack_has_update(self.hd_root / pet_id, entry.sha256)
        )

    def updatable_pet_ids(self) -> tuple[str, ...]:
        return tuple(entry.pet_id for entry in self._catalog if self.has_update(entry.pet_id))

    def installed_size_bytes(self, pet_id: str) -> int:
        return installed_pack_size(self.hd_root / pet_id)

    def refresh_catalog(self, *, silent: bool = False) -> bool:
        if self._stopped or self._catalog_loading:
            return False
        self._catalog_loading = True
        if not silent:
            self._catalog_error = ""
        self.stateChanged.emit()
        worker = threading.Thread(
            target=self._run_catalog_fetch,
            args=(silent,),
            name="DesktopCompanionHdCatalog",
            daemon=True,
        )
        worker.start()
        return True

    def _run_catalog_fetch(self, silent: bool) -> None:
        try:
            entries = self._fetch_catalog(self.server_url)
        except Exception as error:
            if not self._stopped:
                self._catalogFinished.emit(False, (), str(error), silent)
            return
        if not self._stopped:
            self._catalogFinished.emit(True, entries, "", silent)

    def _on_catalog_finished(self, ok: bool, entries: object, error: str, silent: bool) -> None:
        self._catalog_loading = False
        if self._stopped:
            return
        if ok and isinstance(entries, tuple):
            self._catalog = entries
            self.catalog_received_ns = time.monotonic_ns()
            self._catalog_loaded = True
            self._catalog_error = ""
        else:
            self._logger.warning("HD pack catalog fetch failed: %s", error)
            if not silent:
                self._catalog_error = error or "无法获取高清资源包列表。"
        self.stateChanged.emit()

    def download_pack(self, pet_id: str) -> bool:
        if self._stopped or pet_id in self._cancels:
            return False
        entry = self.entry_for(pet_id)
        if entry is None:
            return False
        is_update = self.is_installed(pet_id)
        cancel = threading.Event()
        if not _claim_pack_download(self.hd_root / pet_id, cancel):
            return False
        operation = "正在更新" if is_update else "正在下载"
        self._cancels[pet_id] = cancel
        self._tasks[pet_id] = HdPackTaskState(
            phase="downloading",
            bytes_downloaded=0,
            bytes_total=entry.size_bytes,
            message=f"{operation} {entry.display_name} 高清资源包…",
            is_update=is_update,
        )
        self.stateChanged.emit()
        worker = threading.Thread(
            target=self._run_download,
            args=(entry, cancel),
            name=f"DesktopCompanionHdDownload-{pet_id}",
            daemon=True,
        )
        worker.start()
        return True

    def _run_download(self, entry: HdPackEntry, cancel: threading.Event) -> None:
        last_emitted = float("-inf")

        def on_progress(done: int, total: int) -> None:
            nonlocal last_emitted
            now = time.monotonic()
            if self._stopped:
                return
            if now - last_emitted >= 0.1 or (total > 0 and done >= total):
                last_emitted = now
                self._taskProgress.emit(entry.pet_id, done, total)

        def on_phase(phase: str) -> None:
            if not self._stopped:
                self._taskPhase.emit(entry.pet_id, phase)

        ok, error, cancelled = False, "", False
        try:
            self._install_pack(
                entry,
                self.hd_root,
                progress_cb=on_progress,
                phase_cb=on_phase,
                cancel_event=cancel,
                **({"file_access": self.file_access}
                   if self._install_pack is download_and_install_hd_pack else {}),
            )
            ok = True
        except DownloadCancelledError:
            cancelled = True
        except Exception as exc:
            error = str(exc)
        finally:
            _release_pack_download(self.hd_root / entry.pet_id)
        if not self._stopped:
            self._taskFinished.emit(entry.pet_id, ok, error, cancelled)

    def _on_task_progress(self, pet_id: str, done: int, total: int) -> None:
        if self._stopped:
            return
        current = self.task_for(pet_id)
        if current.phase != "downloading":
            return
        operation = "正在更新" if current.is_update else "正在下载"
        if total > 0:
            pct = min(100, int(done * 100 / total))
            msg = f"{operation}：{pct}%（{format_size(done)} / {format_size(total)}）"
        else:
            msg = f"{operation}：{format_size(done)}"
        self._tasks[pet_id] = replace(current, bytes_downloaded=done, bytes_total=total, message=msg)
        # Keep stateChanged compatible with existing observers. The Hub can update just this row.
        self.progress_pet_id = pet_id
        try:
            self.stateChanged.emit()
        finally:
            self.progress_pet_id = None

    def _on_task_phase(self, pet_id: str, phase: str) -> None:
        if self._stopped:
            return
        if phase == "extracting" and self.task_for(pet_id).phase == "downloading":
            current = self.task_for(pet_id)
            self._tasks[pet_id] = replace(
                current, phase="extracting", message="校验通过，正在解压安装高清资源包…"
            )
            self.stateChanged.emit()

    def _on_task_finished(self, pet_id: str, ok: bool, error: str, cancelled: bool) -> None:
        cancel = self._cancels.pop(pet_id, None)
        if self._stopped:
            return
        if (ok or (cancel is not None and cancel.is_set())) and not self.is_installed(pet_id):
            ok, cancelled = False, True
        if ok:
            finished = HdPackTaskState(is_update=self.task_for(pet_id).is_update)
            self._tasks[pet_id] = finished
            self.stateChanged.emit()
            self.packInstalled.emit(pet_id)
            if self._tasks.get(pet_id) is finished:
                self._tasks.pop(pet_id, None)
            return
        if cancelled:
            self._tasks.pop(pet_id, None)
            self.stateChanged.emit()
            return
        self._logger.warning("HD pack install failed for %s: %s", pet_id, error)
        self._tasks[pet_id] = HdPackTaskState(
            phase="error", message=error or "下载高清资源包失败，请重试。"
        )
        self.stateChanged.emit()

    def cancel_download(self, pet_id: str) -> None:
        cancel = self._cancels.get(pet_id)
        if cancel is not None:
            cancel.set()

    def remove_pack(self, pet_id: str) -> bool:
        if not is_valid_pet_id(pet_id):
            return False
        self.cancel_download(pet_id)
        _remove_pet_pack(self.hd_root / pet_id, file_access=self.file_access)
        self._tasks.pop(pet_id, None)
        self.stateChanged.emit()
        self.packRemoved.emit(pet_id)
        return True

    def shutdown(self) -> None:
        self._stopped = True
        for cancel in list(self._cancels.values()):
            cancel.set()
