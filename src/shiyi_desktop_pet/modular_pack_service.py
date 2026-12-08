"""On-demand cloud download, verification, and management for modular Addon Packs
(e.g. 16:9 widescreen spell domain packs) and standalone Music Packs."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
from pathlib import Path, PurePosixPath
import shutil
import stat
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen
from uuid import uuid4
import zipfile

from PySide6.QtCore import QObject, Qt, Signal

from ._pet_pack_files import is_valid_pet_id
from .addon_pack import ADDON_MANIFEST_NAME, is_valid_addon_id, read_addon_metadata
from .hd_pack_service import (
    _PACK_INSTALL_LOCK,
    _RECEIPT_NAME,
    _is_valid_sha256,
    _validate_http_url,
    HdPackTaskState,
    PackFileAccess,
    installed_pack_size,
    pack_has_update,
)
from .music_pack import BUILTIN_MUSIC_CATALOG_NAME, load_builtin_music_library
from .product import PRODUCT_VERSION, resolve_server_url
from .update_service import DownloadCancelledError, format_size

_LOGGER = logging.getLogger(__name__)
_USER_AGENT = f"DesktopCompanion/{PRODUCT_VERSION}"
_CHUNK_BYTES = 128 * 1024
_MAX_MODULAR_ZIP_BYTES = 2 * 1024 * 1024 * 1024
_MAX_MODULAR_ENTRIES = 1024


@dataclass(frozen=True)
class AddonPackEntry:
    """One optional per-pet addon pack advertised by ``GET /api/v1/addon-packs``."""

    pet_id: str
    addon_id: str
    display_name: str
    category: str
    version: str
    description: str
    filename: str
    download_url: str
    sha256: str
    size_bytes: int
    action_count: int = 0
    resolution: str = ""

    @property
    def key(self) -> str:
        return f"{self.pet_id}/{self.addon_id}"


@dataclass(frozen=True)
class MusicPackEntry:
    """One optional official music pack advertised by ``GET /api/v1/music-packs``."""

    pack_id: str
    display_name: str
    version: str
    description: str
    track_count: int
    filename: str
    download_url: str
    sha256: str
    size_bytes: int


def _safe_extract_modular_zip(
    zip_path: Path,
    dest_dir: Path,
    expected_root_name: str,
    required_manifest: str,
    *,
    pack_name: str,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Extract a modular pack archive safely (zip-slip & symlink protected)."""
    total_extracted = 0
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        if not infos or len(infos) > _MAX_MODULAR_ENTRIES:
            raise ValueError(f"{pack_name}压缩包条目数量异常。")
        stage_root = dest_dir / expected_root_name
        stage_root.mkdir(parents=True, exist_ok=True)
        resolved_root = stage_root.resolve()

        for info in infos:
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消下载。")
            if info.is_dir():
                continue
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise ValueError(f"{pack_name}包含不安全的符号链接。")
            parts = PurePosixPath(info.filename.replace("\\", "/")).parts
            if not parts or any(p in ("", ".", "..") for p in parts):
                raise ValueError(f"{pack_name}包含非法路径：{info.filename}")
            if any(p.casefold() == _RECEIPT_NAME for p in parts):
                raise ValueError(f"{pack_name}不能内置收据文件。")
            # Support either `<root>/<file>` or bare `<file>`
            if parts[0] == expected_root_name and len(parts) >= 2:
                rel_parts = parts[1:]
            else:
                rel_parts = parts
            if len(rel_parts) != 1:
                raise ValueError(f"{pack_name}不支持嵌套子目录：{info.filename}")
            target = (stage_root / rel_parts[0]).resolve()
            target.relative_to(resolved_root)
            with zf.open(info) as src, target.open("wb") as dst:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelledError("已取消下载。")
                    chunk = src.read(_CHUNK_BYTES)
                    if not chunk:
                        break
                    total_extracted += len(chunk)
                    if total_extracted > _MAX_MODULAR_ZIP_BYTES:
                        raise ValueError(f"{pack_name}解压体积超过上限。")
                    dst.write(chunk)

    if not (stage_root / required_manifest).is_file():
        raise ValueError(f"{pack_name}缺少核心清单文件 {required_manifest}。")
    return stage_root


def _download_verify_and_swap(
    *,
    download_url: str,
    sha256: str,
    size_bytes: int,
    target_dir: Path,
    expected_root_name: str,
    required_manifest: str,
    validator: Callable[[Path], None],
    pack_name: str,
    server_url: str | None = None,
    timeout: float = 30.0,
    progress_cb: Callable[[int, int], None] | None = None,
    phase_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    file_access: PackFileAccess | None = None,
) -> Path:
    if not _is_valid_sha256(sha256):
        raise ValueError(f"{pack_name}校验值格式无效。")
    checked_url = _validate_http_url(download_url, pack_name=pack_name)
    parent = target_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = parent / ".tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    token = uuid4().hex[:10]
    staging_dir = tmp_dir / f"{expected_root_name}-{token}"
    staging_dir.mkdir(parents=True, exist_ok=True)
    backup_dir = parent / f".previous-{expected_root_name}-{token}"
    part_path = staging_dir / f"{expected_root_name}.zip.part"

    try:
        if phase_cb is not None:
            phase_cb("downloading")
        req = Request(checked_url, headers={"User-Agent": _USER_AGENT})
        hasher = hashlib.sha256()
        downloaded = 0
        total = max(0, int(size_bytes))
        with urlopen(req, timeout=timeout) as resp:
            if total <= 0:
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit():
                    total = int(cl)
            with part_path.open("wb") as out:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelledError("已取消下载。")
                    chunk = resp.read(_CHUNK_BYTES)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > _MAX_MODULAR_ZIP_BYTES:
                        raise ValueError(f"{pack_name}超过下载大小上限。")
                    if size_bytes > 0 and downloaded > size_bytes:
                        raise ValueError(f"{pack_name}大小校验失败。")
                    out.write(chunk)
                    hasher.update(chunk)
                    if progress_cb is not None:
                        progress_cb(downloaded, total)
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消下载。")
        if downloaded <= 0:
            raise RuntimeError(f"下载的{pack_name}为空。")
        if size_bytes > 0 and downloaded != size_bytes:
            raise ValueError(f"{pack_name}大小校验失败。")
        actual_sha = hasher.hexdigest().lower()
        if not hmac.compare_digest(actual_sha, sha256.lower()):
            raise ValueError(f"{pack_name} SHA-256 校验失败。")

        if phase_cb is not None:
            phase_cb("extracting")
        contents_dir = staging_dir / "contents"
        contents_dir.mkdir()
        staged_pack = _safe_extract_modular_zip(
            part_path,
            contents_dir,
            expected_root_name,
            required_manifest,
            pack_name=pack_name,
            cancel_event=cancel_event,
        )
        validator(staged_pack)
        installed_size = sum(p.stat().st_size for p in staged_pack.rglob("*") if p.is_file())
        with (staged_pack / _RECEIPT_NAME).open("x", encoding="utf-8") as receipt:
            json.dump(
                {"sha256": actual_sha, "size_bytes": downloaded, "installed_size_bytes": installed_size},
                receipt,
            )

        access = (
            file_access.changing(target_dir, cancel_event)
            if file_access is not None and target_dir.is_dir()
            else nullcontext()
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
                staged_pack.replace(target_dir)
            except BaseException:
                if backup_dir.exists():
                    backup_dir.replace(target_dir)
                raise
        shutil.rmtree(backup_dir, ignore_errors=True)
        return target_dir
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)
        with _PACK_INSTALL_LOCK:
            try:
                tmp_dir.rmdir()
            except OSError:
                pass


def fetch_addon_pack_catalog(server_url: str, *, timeout: float = 10.0) -> tuple[AddonPackEntry, ...]:
    base = server_url.rstrip("/")
    req = Request(f"{base}/api/v1/addon-packs", headers={"User-Agent": _USER_AGENT})
    try:
        with urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        if err.code == 404:
            return ()
        raise RuntimeError(f"获取扩展资源包列表失败（HTTP {err.code}）。") from err
    except (URLError, TimeoutError, OSError) as err:
        raise RuntimeError(f"无法连接服务器：{err}") from err
    if not isinstance(payload, dict) or not isinstance(payload.get("packs"), list):
        return ()
    entries: list[AddonPackEntry] = []
    for raw in payload["packs"]:
        if not isinstance(raw, dict):
            continue
        pet_id = str(raw.get("pet_id") or "").strip()
        addon_id = str(raw.get("addon_id") or "").strip()
        sha = str(raw.get("sha256") or "").strip().lower()
        dl = str(raw.get("download_url") or "").strip()
        if not is_valid_pet_id(pet_id) or not is_valid_addon_id(addon_id) or not _is_valid_sha256(sha) or not dl:
            continue
        if dl.startswith("/"):
            dl = urljoin(base + "/", dl.lstrip("/"))
        entries.append(
            AddonPackEntry(
                pet_id=pet_id,
                addon_id=addon_id,
                display_name=str(raw.get("display_name") or addon_id).strip(),
                category=str(raw.get("category") or "wide-spells").strip(),
                version=str(raw.get("version") or "1.0.0").strip(),
                description=str(raw.get("description") or "").strip(),
                filename=str(raw.get("filename") or f"{pet_id}-{addon_id}.zip").strip(),
                download_url=dl,
                sha256=sha,
                size_bytes=max(0, int(raw.get("size_bytes") or 0)),
                action_count=max(0, int(raw.get("action_count") or 0)),
                resolution=str(raw.get("resolution") or "").strip(),
            )
        )
    return tuple(entries)


def fetch_music_pack_catalog(server_url: str, *, timeout: float = 10.0) -> tuple[MusicPackEntry, ...]:
    base = server_url.rstrip("/")
    req = Request(f"{base}/api/v1/music-packs", headers={"User-Agent": _USER_AGENT})
    try:
        with urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        if err.code == 404:
            return ()
        raise RuntimeError(f"获取音乐资源包列表失败（HTTP {err.code}）。") from err
    except (URLError, TimeoutError, OSError) as err:
        raise RuntimeError(f"无法连接服务器：{err}") from err
    if not isinstance(payload, dict) or not isinstance(payload.get("packs"), list):
        return ()
    entries: list[MusicPackEntry] = []
    for raw in payload["packs"]:
        if not isinstance(raw, dict):
            continue
        pack_id = str(raw.get("pack_id") or "").strip()
        sha = str(raw.get("sha256") or "").strip().lower()
        dl = str(raw.get("download_url") or "").strip()
        if not is_valid_addon_id(pack_id) or not _is_valid_sha256(sha) or not dl:
            continue
        if dl.startswith("/"):
            dl = urljoin(base + "/", dl.lstrip("/"))
        entries.append(
            MusicPackEntry(
                pack_id=pack_id,
                display_name=str(raw.get("display_name") or pack_id).strip(),
                version=str(raw.get("version") or "1.0.0").strip(),
                description=str(raw.get("description") or "").strip(),
                track_count=max(0, int(raw.get("track_count") or 0)),
                filename=str(raw.get("filename") or f"{pack_id}.zip").strip(),
                download_url=dl,
                sha256=sha,
                size_bytes=max(0, int(raw.get("size_bytes") or 0)),
            )
        )
    return tuple(entries)


def download_and_install_addon_pack(
    entry: AddonPackEntry,
    addon_root: Path,
    *,
    server_url: str | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    phase_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    file_access: PackFileAccess | None = None,
) -> Path:
    def _validate(staged: Path) -> None:
        raw = read_addon_metadata(staged)
        if raw.get("petId") != entry.pet_id or raw.get("addonId") != entry.addon_id:
            raise ValueError("扩展包清单与目标角色/ID 不匹配。")

    return _download_verify_and_swap(
        download_url=entry.download_url,
        sha256=entry.sha256,
        size_bytes=entry.size_bytes,
        target_dir=addon_root / entry.pet_id / entry.addon_id,
        expected_root_name=entry.addon_id,
        required_manifest=ADDON_MANIFEST_NAME,
        validator=_validate,
        pack_name=f"扩展包「{entry.display_name}」",
        server_url=server_url,
        progress_cb=progress_cb,
        phase_cb=phase_cb,
        cancel_event=cancel_event,
        file_access=file_access,
    )


def download_and_install_music_pack(
    entry: MusicPackEntry,
    music_packs_root: Path,
    *,
    server_url: str | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    phase_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    file_access: PackFileAccess | None = None,
) -> Path:
    def _validate(staged: Path) -> None:
        tracks = load_builtin_music_library(staged)
        if not tracks:
            raise ValueError("音乐包内未找到有效音轨。")

    return _download_verify_and_swap(
        download_url=entry.download_url,
        sha256=entry.sha256,
        size_bytes=entry.size_bytes,
        target_dir=music_packs_root / entry.pack_id,
        expected_root_name=entry.pack_id,
        required_manifest=BUILTIN_MUSIC_CATALOG_NAME,
        validator=_validate,
        pack_name=f"音乐包「{entry.display_name}」",
        server_url=server_url,
        progress_cb=progress_cb,
        phase_cb=phase_cb,
        cancel_event=cancel_event,
        file_access=file_access,
    )


class AddonPackController(QObject):
    """Non-blocking Qt controller for modular per-pet addon packs (e.g. widescreen spells)."""

    stateChanged = Signal()
    packInstalled = Signal(str, str)  # pet_id, addon_id
    packRemoved = Signal(str, str)

    _catalogFinished = Signal(bool, object, str, bool)
    _taskProgress = Signal(str, object, object)
    _taskPhase = Signal(str, str)
    _taskFinished = Signal(str, bool, str, bool)

    def __init__(
        self,
        *,
        server_url: str | None = None,
        addon_root: Path | None = None,
        catalog_fetcher: Callable[[str], tuple[AddonPackEntry, ...]] | None = None,
        installer: Callable[..., Path] | None = None,
        logger: logging.Logger | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.server_url = resolve_server_url(server_url)
        self.addon_root = Path(addon_root) if addon_root is not None else Path.cwd() / "addon-packs"
        self._fetch_catalog = catalog_fetcher or fetch_addon_pack_catalog
        self._install_pack = installer or download_and_install_addon_pack
        self.file_access: PackFileAccess | None = None
        self._logger = logger or _LOGGER

        self._catalog: tuple[AddonPackEntry, ...] = ()
        self._catalog_loading = False
        self._catalog_loaded = False
        self._catalog_error = ""
        self._tasks: dict[str, HdPackTaskState] = {}
        self._cancels: dict[str, threading.Event] = {}
        self._progress_key: str | None = None
        self._stopped = False

        self._catalogFinished.connect(self._on_catalog_finished, Qt.ConnectionType.QueuedConnection)
        self._taskProgress.connect(self._on_task_progress, Qt.ConnectionType.QueuedConnection)
        self._taskPhase.connect(self._on_task_phase, Qt.ConnectionType.QueuedConnection)
        self._taskFinished.connect(self._on_task_finished, Qt.ConnectionType.QueuedConnection)

    @property
    def catalog(self) -> tuple[AddonPackEntry, ...]:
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

    @property
    def progress_key(self) -> str | None:
        return self._progress_key

    def set_addon_root(self, addon_root: Path) -> None:
        self.addon_root = Path(addon_root)
        self.stateChanged.emit()

    def pack_dir(self, pet_id: str, addon_id: str) -> Path:
        return self.addon_root / pet_id / addon_id

    def is_installed(self, pet_id: str, addon_id: str) -> bool:
        p = self.pack_dir(pet_id, addon_id)
        try:
            return p.is_dir() and not p.is_symlink() and (p / ADDON_MANIFEST_NAME).is_file()
        except OSError:
            return False

    def installed_size_bytes(self, pet_id: str, addon_id: str) -> int:
        if not self.is_installed(pet_id, addon_id):
            return 0
        return installed_pack_size(self.pack_dir(pet_id, addon_id))

    def has_update(self, entry: AddonPackEntry) -> bool:
        if not self.is_installed(entry.pet_id, entry.addon_id):
            return False
        return pack_has_update(self.pack_dir(entry.pet_id, entry.addon_id), entry.sha256)

    def updatable_keys(self) -> tuple[str, ...]:
        return tuple(e.key for e in self._catalog if self.has_update(e))

    def task_for(self, pet_id: str, addon_id: str) -> HdPackTaskState:
        return self._tasks.get(f"{pet_id}/{addon_id}", HdPackTaskState())

    def task_for_key(self, key: str) -> HdPackTaskState:
        return self._tasks.get(key, HdPackTaskState())

    def entries_for_pet(self, pet_id: str) -> tuple[AddonPackEntry, ...]:
        return tuple(e for e in self.all_known_entries() if e.pet_id == pet_id)

    def all_known_entries(self) -> tuple[AddonPackEntry, ...]:
        """Union of cloud catalog entries + locally installed addons (works offline too)."""
        by_key: dict[str, AddonPackEntry] = {e.key: e for e in self._catalog}
        if self.addon_root.is_dir():
            try:
                pet_dirs = sorted(self.addon_root.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                pet_dirs = []
            for pdir in pet_dirs:
                if pdir.name.startswith(".") or not pdir.is_dir() or not is_valid_pet_id(pdir.name):
                    continue
                try:
                    adirs = sorted(pdir.iterdir(), key=lambda p: p.name.lower())
                except OSError:
                    continue
                for adir in adirs:
                    if adir.name.startswith(".") or not adir.is_dir() or not is_valid_addon_id(adir.name):
                        continue
                    key = f"{pdir.name}/{adir.name}"
                    if key in by_key:
                        continue
                    try:
                        raw = read_addon_metadata(adir)
                    except Exception:
                        continue
                    acts = raw.get("actions")
                    by_key[key] = AddonPackEntry(
                        pet_id=pdir.name,
                        addon_id=adir.name,
                        display_name=str(raw.get("displayName") or adir.name),
                        category=str(raw.get("category") or "wide-spells"),
                        version=str(raw.get("version") or "1.0.0"),
                        description=str(raw.get("description") or ""),
                        filename=f"{pdir.name}-{adir.name}.zip",
                        download_url="",
                        sha256="",
                        size_bytes=installed_pack_size(adir),
                        action_count=len(acts) if isinstance(acts, dict) else 0,
                        resolution="",
                    )
        return tuple(by_key.values())

    def refresh_catalog(self, *, silent: bool = False) -> None:
        if self._catalog_loading or self._stopped:
            return
        self._catalog_loading = True
        if not silent:
            self._catalog_error = ""
        self.stateChanged.emit()

        def worker() -> None:
            try:
                entries = self._fetch_catalog(self.server_url)
                self._catalogFinished.emit(True, entries, "", silent)
            except Exception as err:
                self._catalogFinished.emit(False, (), str(err), silent)

        threading.Thread(target=worker, daemon=True, name="addon-pack-catalog").start()

    def _on_catalog_finished(self, ok: bool, entries: object, error: str, silent: bool) -> None:
        self._catalog_loading = False
        if ok:
            self._catalog = tuple(entries) if isinstance(entries, (list, tuple)) else ()
            self._catalog_loaded = True
            self._catalog_error = ""
        elif not silent:
            self._catalog_error = error
        self.stateChanged.emit()

    def start_download(self, pet_id: str, addon_id: str) -> None:
        key = f"{pet_id}/{addon_id}"
        if self._stopped or key in self._cancels:
            return
        entry = next((e for e in self._catalog if e.key == key), None)
        if entry is None or not entry.download_url:
            self._tasks[key] = HdPackTaskState(phase="error", message="云端目录暂未发布该扩展包。")
            self.stateChanged.emit()
            return
        cancel_ev = threading.Event()
        self._cancels[key] = cancel_ev
        is_update = self.is_installed(pet_id, addon_id)
        self._tasks[key] = HdPackTaskState(
            phase="downloading",
            bytes_total=entry.size_bytes,
            message="正在连接服务器…",
            is_update=is_update,
        )
        self.stateChanged.emit()

        def worker() -> None:
            try:
                self._install_pack(
                    entry,
                    self.addon_root,
                    server_url=self.server_url,
                    progress_cb=lambda dl, tot: self._taskProgress.emit(key, dl, tot),
                    phase_cb=lambda ph: self._taskPhase.emit(key, ph),
                    cancel_event=cancel_ev,
                    file_access=self.file_access,
                )
                self._taskFinished.emit(key, True, "", False)
            except DownloadCancelledError:
                self._taskFinished.emit(key, False, "", True)
            except Exception as err:
                self._taskFinished.emit(key, False, str(err), False)

        threading.Thread(target=worker, daemon=True, name=f"addon-dl-{pet_id}-{addon_id}").start()

    def cancel_download(self, pet_id: str, addon_id: str) -> None:
        ev = self._cancels.get(f"{pet_id}/{addon_id}")
        if ev is not None:
            ev.set()

    def remove_pack(self, pet_id: str, addon_id: str) -> bool:
        key = f"{pet_id}/{addon_id}"
        if key in self._cancels:
            return False
        target = self.pack_dir(pet_id, addon_id)
        if not target.exists():
            return False
        access = self.file_access.changing(target, None) if self.file_access is not None else nullcontext()
        try:
            with access, _PACK_INSTALL_LOCK:
                shutil.rmtree(target)
                try:
                    target.parent.rmdir()
                except OSError:
                    pass
        except OSError as err:
            self._tasks[key] = HdPackTaskState(phase="error", message=f"删除扩展包失败：{err}")
            self.stateChanged.emit()
            return False
        self._tasks.pop(key, None)
        self.packRemoved.emit(pet_id, addon_id)
        self.stateChanged.emit()
        return True

    def _on_task_progress(self, key: str, downloaded: object, total: object) -> None:
        cur = self._tasks.get(key)
        if cur is None or cur.phase != "downloading":
            return
        dl = int(downloaded or 0)
        tot = int(total or cur.bytes_total)
        msg = f"正在下载… {format_size(dl)} / {format_size(tot)}" if tot > 0 else f"正在下载… {format_size(dl)}"
        self._tasks[key] = HdPackTaskState(
            phase="downloading",
            bytes_downloaded=dl,
            bytes_total=tot,
            message=msg,
            is_update=cur.is_update,
        )
        self._progress_key = key
        try:
            self.stateChanged.emit()
        finally:
            self._progress_key = None

    def _on_task_phase(self, key: str, phase: str) -> None:
        cur = self._tasks.get(key, HdPackTaskState())
        msg = "正在校验并解压安装…" if phase == "extracting" else cur.message
        self._tasks[key] = HdPackTaskState(
            phase=phase,
            bytes_downloaded=cur.bytes_downloaded,
            bytes_total=cur.bytes_total,
            message=msg,
            is_update=cur.is_update,
        )
        self.stateChanged.emit()

    def _on_task_finished(self, key: str, ok: bool, error: str, cancelled: bool) -> None:
        self._cancels.pop(key, None)
        pet_id, _, addon_id = key.partition("/")
        if ok:
            self._tasks.pop(key, None)
            self.packInstalled.emit(pet_id, addon_id)
        elif cancelled:
            self._tasks.pop(key, None)
        else:
            self._tasks[key] = HdPackTaskState(phase="error", message=error or "下载失败。")
        self.stateChanged.emit()

    def stop(self) -> None:
        self._stopped = True
        for ev in list(self._cancels.values()):
            ev.set()

    def shutdown(self) -> None:
        self.stop()


class MusicPackController(QObject):
    """Non-blocking Qt controller for optional standalone official music packs."""

    stateChanged = Signal()
    packInstalled = Signal(str)  # pack_id
    packRemoved = Signal(str)

    _catalogFinished = Signal(bool, object, str, bool)
    _taskProgress = Signal(str, object, object)
    _taskPhase = Signal(str, str)
    _taskFinished = Signal(str, bool, str, bool)

    def __init__(
        self,
        *,
        server_url: str | None = None,
        music_packs_root: Path | None = None,
        catalog_fetcher: Callable[[str], tuple[MusicPackEntry, ...]] | None = None,
        installer: Callable[..., Path] | None = None,
        logger: logging.Logger | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.server_url = resolve_server_url(server_url)
        self.music_packs_root = Path(music_packs_root) if music_packs_root is not None else Path.cwd() / "music-packs"
        self._fetch_catalog = catalog_fetcher or fetch_music_pack_catalog
        self._install_pack = installer or download_and_install_music_pack
        self.file_access: PackFileAccess | None = None
        self._logger = logger or _LOGGER

        self._catalog: tuple[MusicPackEntry, ...] = ()
        self._catalog_loading = False
        self._catalog_loaded = False
        self._catalog_error = ""
        self._tasks: dict[str, HdPackTaskState] = {}
        self._cancels: dict[str, threading.Event] = {}
        self._progress_key: str | None = None
        self._stopped = False

        self._catalogFinished.connect(self._on_catalog_finished, Qt.ConnectionType.QueuedConnection)
        self._taskProgress.connect(self._on_task_progress, Qt.ConnectionType.QueuedConnection)
        self._taskPhase.connect(self._on_task_phase, Qt.ConnectionType.QueuedConnection)
        self._taskFinished.connect(self._on_task_finished, Qt.ConnectionType.QueuedConnection)

    @property
    def catalog(self) -> tuple[MusicPackEntry, ...]:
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

    @property
    def progress_key(self) -> str | None:
        return self._progress_key

    def set_music_packs_root(self, root: Path) -> None:
        self.music_packs_root = Path(root)
        self.stateChanged.emit()

    def pack_dir(self, pack_id: str) -> Path:
        return self.music_packs_root / pack_id

    def is_installed(self, pack_id: str) -> bool:
        p = self.pack_dir(pack_id)
        try:
            return p.is_dir() and not p.is_symlink() and (p / BUILTIN_MUSIC_CATALOG_NAME).is_file()
        except OSError:
            return False

    def installed_size_bytes(self, pack_id: str) -> int:
        if not self.is_installed(pack_id):
            return 0
        return installed_pack_size(self.pack_dir(pack_id))

    def has_update(self, entry: MusicPackEntry) -> bool:
        if not self.is_installed(entry.pack_id):
            return False
        return pack_has_update(self.pack_dir(entry.pack_id), entry.sha256)

    def updatable_keys(self) -> tuple[str, ...]:
        return tuple(e.pack_id for e in self._catalog if self.has_update(e))

    def task_for(self, pack_id: str) -> HdPackTaskState:
        return self._tasks.get(pack_id, HdPackTaskState())

    def task_for_key(self, key: str) -> HdPackTaskState:
        return self.task_for(key)

    def all_known_entries(self) -> tuple[MusicPackEntry, ...]:
        """Union of cloud catalog entries + locally installed music packs (works offline too)."""
        by_id: dict[str, MusicPackEntry] = {e.pack_id: e for e in self._catalog}
        if self.music_packs_root.is_dir():
            try:
                dirs = sorted(self.music_packs_root.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                dirs = []
            for pdir in dirs:
                if pdir.name.startswith(".") or not pdir.is_dir() or not is_valid_addon_id(pdir.name):
                    continue
                if pdir.name in by_id:
                    continue
                cat_path = pdir / BUILTIN_MUSIC_CATALOG_NAME
                if not cat_path.is_file():
                    continue
                tracks = load_builtin_music_library(pdir)
                if not tracks:
                    continue
                title = pdir.name
                desc = ""
                try:
                    raw = json.loads(cat_path.read_text(encoding="utf-8"))
                    title = str(raw.get("displayName") or raw.get("title") or pdir.name)
                    desc = str(raw.get("description") or "")
                except Exception:
                    pass
                by_id[pdir.name] = MusicPackEntry(
                    pack_id=pdir.name,
                    display_name=title,
                    version="1.0.0",
                    description=desc,
                    track_count=len(tracks),
                    filename=f"{pdir.name}.zip",
                    download_url="",
                    sha256="",
                    size_bytes=installed_pack_size(pdir),
                )
        return tuple(by_id.values())

    def refresh_catalog(self, *, silent: bool = False) -> None:
        if self._catalog_loading or self._stopped:
            return
        self._catalog_loading = True
        if not silent:
            self._catalog_error = ""
        self.stateChanged.emit()

        def worker() -> None:
            try:
                entries = self._fetch_catalog(self.server_url)
                self._catalogFinished.emit(True, entries, "", silent)
            except Exception as err:
                self._catalogFinished.emit(False, (), str(err), silent)

        threading.Thread(target=worker, daemon=True, name="music-pack-catalog").start()

    def _on_catalog_finished(self, ok: bool, entries: object, error: str, silent: bool) -> None:
        self._catalog_loading = False
        if ok:
            self._catalog = tuple(entries) if isinstance(entries, (list, tuple)) else ()
            self._catalog_loaded = True
            self._catalog_error = ""
        elif not silent:
            self._catalog_error = error
        self.stateChanged.emit()

    def start_download(self, pack_id: str) -> None:
        if self._stopped or pack_id in self._cancels:
            return
        entry = next((e for e in self._catalog if e.pack_id == pack_id), None)
        if entry is None or not entry.download_url:
            self._tasks[pack_id] = HdPackTaskState(phase="error", message="云端目录暂未发布该音乐包。")
            self.stateChanged.emit()
            return
        cancel_ev = threading.Event()
        self._cancels[pack_id] = cancel_ev
        is_update = self.is_installed(pack_id)
        self._tasks[pack_id] = HdPackTaskState(
            phase="downloading",
            bytes_total=entry.size_bytes,
            message="正在连接服务器…",
            is_update=is_update,
        )
        self.stateChanged.emit()

        def worker() -> None:
            try:
                self._install_pack(
                    entry,
                    self.music_packs_root,
                    server_url=self.server_url,
                    progress_cb=lambda dl, tot: self._taskProgress.emit(pack_id, dl, tot),
                    phase_cb=lambda ph: self._taskPhase.emit(pack_id, ph),
                    cancel_event=cancel_ev,
                    file_access=self.file_access,
                )
                self._taskFinished.emit(pack_id, True, "", False)
            except DownloadCancelledError:
                self._taskFinished.emit(pack_id, False, "", True)
            except Exception as err:
                self._taskFinished.emit(pack_id, False, str(err), False)

        threading.Thread(target=worker, daemon=True, name=f"music-dl-{pack_id}").start()

    def cancel_download(self, pack_id: str) -> None:
        ev = self._cancels.get(pack_id)
        if ev is not None:
            ev.set()

    def remove_pack(self, pack_id: str) -> bool:
        if pack_id in self._cancels:
            return False
        target = self.pack_dir(pack_id)
        if not target.exists():
            return False
        access = self.file_access.changing(target, None) if self.file_access is not None else nullcontext()
        try:
            with access, _PACK_INSTALL_LOCK:
                shutil.rmtree(target)
        except OSError as err:
            self._tasks[pack_id] = HdPackTaskState(phase="error", message=f"删除音乐包失败：{err}")
            self.stateChanged.emit()
            return False
        self._tasks.pop(pack_id, None)
        self.packRemoved.emit(pack_id)
        self.stateChanged.emit()
        return True

    def _on_task_progress(self, pack_id: str, downloaded: object, total: object) -> None:
        cur = self._tasks.get(pack_id)
        if cur is None or cur.phase != "downloading":
            return
        dl = int(downloaded or 0)
        tot = int(total or cur.bytes_total)
        msg = f"正在下载… {format_size(dl)} / {format_size(tot)}" if tot > 0 else f"正在下载… {format_size(dl)}"
        self._tasks[pack_id] = HdPackTaskState(
            phase="downloading",
            bytes_downloaded=dl,
            bytes_total=tot,
            message=msg,
            is_update=cur.is_update,
        )
        self._progress_key = pack_id
        try:
            self.stateChanged.emit()
        finally:
            self._progress_key = None

    def _on_task_phase(self, pack_id: str, phase: str) -> None:
        cur = self._tasks.get(pack_id, HdPackTaskState())
        msg = "正在校验并解压安装…" if phase == "extracting" else cur.message
        self._tasks[pack_id] = HdPackTaskState(
            phase=phase,
            bytes_downloaded=cur.bytes_downloaded,
            bytes_total=cur.bytes_total,
            message=msg,
            is_update=cur.is_update,
        )
        self.stateChanged.emit()

    def _on_task_finished(self, pack_id: str, ok: bool, error: str, cancelled: bool) -> None:
        self._cancels.pop(pack_id, None)
        if ok:
            self._tasks.pop(pack_id, None)
            self.packInstalled.emit(pack_id)
        elif cancelled:
            self._tasks.pop(pack_id, None)
        else:
            self._tasks[pack_id] = HdPackTaskState(phase="error", message=error or "下载失败。")
        self.stateChanged.emit()

    def stop(self) -> None:
        self._stopped = True
        for ev in list(self._cancels.values()):
            ev.set()

    def shutdown(self) -> None:
        self.stop()
