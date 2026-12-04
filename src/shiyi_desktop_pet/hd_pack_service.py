"""Optional HD resource pack catalog, SHA-256 verified download, and local management."""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import hmac
import json
import logging
from pathlib import Path
import shutil
import threading
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from PySide6.QtCore import QObject, Qt, Signal

from ._pet_manifest import _load_manifest
from ._pet_pack_files import _MANIFEST_NAME, _read_manifest, is_valid_pet_id
from .product import PRODUCT_VERSION, resolve_server_url
from .update_service import DownloadCancelledError, format_size


_LOGGER = logging.getLogger(__name__)
_DOWNLOAD_CHUNK_BYTES = 64 * 1024


def _validate_http_url(url: str) -> str:
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("无效的高清资源包下载地址。")
    return parsed.geturl()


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


def _safe_extract_hd_zip(zip_path: Path, staging_dir: Path, pet_id: str) -> Path:
    """Safely extract a pet HD zip with Zip-Slip protection and manifest validation."""
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    pet_stage = staging_dir / pet_id
    pet_stage.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = [info for info in zf.infolist() if not info.is_dir()]
        if not infos:
            raise ValueError("高清资源包压缩文件为空。")

        # Detect optional single top-level `<pet_id>/` prefix
        normalized_names = [info.filename.replace("\\", "/").strip("/") for info in infos]
        strip_prefix = ""
        if all(name.startswith(f"{pet_id}/") for name in normalized_names):
            strip_prefix = f"{pet_id}/"

        resolved_root = pet_stage.resolve()
        for info, rel in zip(infos, normalized_names):
            # Reject symlinks in zip
            unix_mode = info.external_attr >> 16
            if (unix_mode & 0o170000) == 0o120000:
                raise ValueError("高清资源包不允许包含符号链接。")
            if strip_prefix:
                rel = rel[len(strip_prefix):]
            if not rel or rel.startswith("/") or ".." in Path(rel).parts:
                raise ValueError(f"高清资源包包含非法路径：{info.filename}")
            dest = (pet_stage / rel).resolve()
            try:
                dest.relative_to(resolved_root)
            except ValueError as error:
                raise ValueError(f"高清资源包路径越界：{info.filename}") from error
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, dest.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=_DOWNLOAD_CHUNK_BYTES)

    manifest_path, manifest = _read_manifest(pet_stage)
    definition = _load_manifest(manifest, manifest_path, is_bundled=True)
    if definition.pet_id != pet_id:
        raise ValueError(f"资源包内宠物 ID（{definition.pet_id}）与目标（{pet_id}）不匹配。")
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
) -> Path:
    url = _validate_http_url(entry.download_url)
    hd_root = Path(hd_root)
    tmp_dir = hd_root / ".tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    part_path = tmp_dir / f"{entry.pet_id}.zip.part"
    staging_dir = tmp_dir / f"stage_{entry.pet_id}"

    request = urllib.request.Request(
        url,
        headers={"User-Agent": f"DesktopCompanion/{PRODUCT_VERSION}"},
        method="GET",
    )
    open_fn = opener or urllib.request.urlopen
    hasher = hashlib.sha256()
    downloaded = 0
    total = entry.size_bytes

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
            raise RuntimeError("下载的高清资源包为空。")
        if entry.sha256:
            actual = hasher.hexdigest().lower()
            if not hmac.compare_digest(actual, entry.sha256.lower()):
                raise ValueError("高清资源包 SHA-256 校验失败，已自动清理。")

        if phase_cb is not None:
            phase_cb("extracting")
        pet_stage = _safe_extract_hd_zip(part_path, staging_dir, entry.pet_id)

        target_dir = hd_root / entry.pet_id
        backup_dir = tmp_dir / f"old_{entry.pet_id}"
        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
        if target_dir.exists():
            target_dir.replace(backup_dir)
        try:
            pet_stage.replace(target_dir)
        except BaseException:
            if backup_dir.exists() and not target_dir.exists():
                backup_dir.replace(target_dir)
            raise
        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
        return target_dir
    finally:
        part_path.unlink(missing_ok=True)
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        try:
            if tmp_dir.exists() and not any(tmp_dir.iterdir()):
                tmp_dir.rmdir()
        except OSError:
            pass


class HdPackController(QObject):
    """Non-blocking Qt controller for optional HD pet resource packs."""

    stateChanged = Signal()
    packInstalled = Signal(str)
    packRemoved = Signal(str)

    _catalogFinished = Signal(bool, object, str, bool)
    _taskProgress = Signal(str, int, int)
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
        self._fetch_catalog = catalog_fetcher or fetch_hd_pack_catalog
        self._install_pack = installer or download_and_install_hd_pack
        self._logger = logger or _LOGGER

        self._catalog: tuple[HdPackEntry, ...] = ()
        self._catalog_loading = False
        self._catalog_loaded = False
        self._catalog_error = ""
        self._tasks: dict[str, HdPackTaskState] = {}
        self._cancels: dict[str, threading.Event] = {}
        self._stopped = False

        self._catalogFinished.connect(self._on_catalog_finished, Qt.ConnectionType.QueuedConnection)
        self._taskProgress.connect(self._on_task_progress, Qt.ConnectionType.QueuedConnection)
        self._taskPhase.connect(self._on_task_phase, Qt.ConnectionType.QueuedConnection)
        self._taskFinished.connect(self._on_task_finished, Qt.ConnectionType.QueuedConnection)

    @property
    def catalog(self) -> tuple[HdPackEntry, ...]:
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

    def entry_for(self, pet_id: str) -> HdPackEntry | None:
        return next((item for item in self._catalog if item.pet_id == pet_id), None)

    def task_for(self, pet_id: str) -> HdPackTaskState:
        return self._tasks.get(pet_id, HdPackTaskState())

    def is_installed(self, pet_id: str) -> bool:
        if not is_valid_pet_id(pet_id):
            return False
        return (self.hd_root / pet_id / _MANIFEST_NAME).is_file()

    def installed_size_bytes(self, pet_id: str) -> int:
        target = self.hd_root / pet_id
        if not target.is_dir():
            return 0
        try:
            return sum(p.stat().st_size for p in target.rglob("*") if p.is_file())
        except OSError:
            return 0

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
            self._catalog_loaded = True
            self._catalog_error = ""
        else:
            self._logger.warning("HD pack catalog fetch failed: %s", error)
            if not silent:
                self._catalog_error = error or "无法获取高清资源包列表。"
        self.stateChanged.emit()

    def download_pack(self, pet_id: str) -> bool:
        if self._stopped:
            return False
        entry = self.entry_for(pet_id)
        if entry is None:
            return False
        current = self.task_for(pet_id)
        if current.phase in {"downloading", "extracting"}:
            return False
        cancel = threading.Event()
        self._cancels[pet_id] = cancel
        self._tasks[pet_id] = HdPackTaskState(
            phase="downloading",
            bytes_downloaded=0,
            bytes_total=entry.size_bytes,
            message=f"正在下载 {entry.display_name} 高清包…",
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
        last_emitted = [-1]

        def on_progress(done: int, total: int) -> None:
            if self._stopped:
                return
            if done - last_emitted[0] >= 256 * 1024 or (total > 0 and done >= total):
                last_emitted[0] = done
                self._taskProgress.emit(entry.pet_id, done, total)

        def on_phase(phase: str) -> None:
            if not self._stopped:
                self._taskPhase.emit(entry.pet_id, phase)

        try:
            self._install_pack(
                entry,
                self.hd_root,
                progress_cb=on_progress,
                phase_cb=on_phase,
                cancel_event=cancel,
            )
        except DownloadCancelledError as error:
            if not self._stopped:
                self._taskFinished.emit(entry.pet_id, False, str(error), True)
            return
        except Exception as error:
            if not self._stopped:
                self._taskFinished.emit(entry.pet_id, False, str(error), False)
            return
        if not self._stopped:
            self._taskFinished.emit(entry.pet_id, True, "", False)

    def _on_task_progress(self, pet_id: str, done: int, total: int) -> None:
        if self._stopped:
            return
        current = self.task_for(pet_id)
        if current.phase != "downloading":
            return
        if total > 0:
            pct = min(100, int(done * 100 / total))
            msg = f"正在下载：{pct}%（{format_size(done)} / {format_size(total)}）"
        else:
            msg = f"正在下载：{format_size(done)}"
        self._tasks[pet_id] = HdPackTaskState("downloading", done, total, msg)
        self.stateChanged.emit()

    def _on_task_phase(self, pet_id: str, phase: str) -> None:
        if self._stopped:
            return
        if phase == "extracting":
            current = self.task_for(pet_id)
            self._tasks[pet_id] = replace(
                current, phase="extracting", message="校验通过，正在解压安装高清资源包…"
            )
            self.stateChanged.emit()

    def _on_task_finished(self, pet_id: str, ok: bool, error: str, cancelled: bool) -> None:
        self._cancels.pop(pet_id, None)
        if self._stopped:
            return
        if ok:
            self._tasks.pop(pet_id, None)
            self.stateChanged.emit()
            self.packInstalled.emit(pet_id)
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
        target = self.hd_root / pet_id
        if target.exists():
            shutil.rmtree(target)
        self._tasks.pop(pet_id, None)
        self.stateChanged.emit()
        self.packRemoved.emit(pet_id)
        return True

    def shutdown(self) -> None:
        self._stopped = True
        for cancel in list(self._cancels.values()):
            cancel.set()
