"""On-demand cloud download, verification, and management for modular Addon Packs
(e.g. 16:9 widescreen spell domain packs) and standalone Music Packs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
import hmac
import json
import logging
from pathlib import Path
import stat
import threading
from urllib.error import HTTPError, URLError
from urllib.request import Request
from uuid import uuid4

from PySide6.QtCore import QObject, Qt, QTimer, Signal

from ._animation_atlas import _inspect_atlas_headers
from ._catalog_signing import catalog_signature_required, verified_catalog
from ._pack_archive_io import (
    InstallSettingsState,
    _directory_identity,
    catalog_http_url,
    checked_directory,
    cleanup_pack_staging,
    contained_path,
    download_size,
    open_http as urlopen,
    pack_content_digest,
    path_info,
    read_bounded,
    recover_pack_install_journals,
    response_http_url,
    safe_extract_zip,
    stream_download,
    throttled_download_progress,
    validate_http_url as _validate_http_url,
)
from ._pet_pack_files import is_valid_pet_id
from ._pet_manifest import _parse_atlases
from .addon_pack import ADDON_MANIFEST_NAME, is_valid_addon_id, read_addon_metadata
from .hd_pack_service import (
    _PACK_INSTALL_LOCK,
    _RECEIPT_NAME,
    _discard_pack_staging,
    _is_valid_sha256,
    _pack_swap_busy,
    HdPackTaskState,
    PackFileAccess,
    PackInstallTransaction,
    PackRemovalCheck,
    _PackController,
    installed_pack_size,
    pack_has_update,
    quarantine_pack_directories,
    read_installed_pack_sha256,
)
from .large_install_gate import ConfirmLargeInstall, InstallRequest, confirm_install_request
from .music_pack import BUILTIN_MUSIC_CATALOG_NAME, load_builtin_music_library
from .product import PRODUCT_VERSION, resolve_server_url
from .update_service import DownloadCancelledError, format_size

_LOGGER = logging.getLogger(__name__)
_USER_AGENT = f"DesktopCompanion/{PRODUCT_VERSION}"
_CHUNK_BYTES = 128 * 1024
_MAX_CATALOG_BYTES = 2 * 1024 * 1024
_MAX_MODULAR_PACK_BYTES = 2560 * 1024 * 1024
_MAX_MODULAR_ENTRIES = 1024
_MAX_ADDON_PACK_BYTES = 8192 * 1024 * 1024
_MAX_ADDON_ENTRIES = 8192
_MAX_ADDON_MEMBER_BYTES = 256 * 1024 * 1024
_ADDON_ARCHIVE_HEADER = "X-DesktopCompanion-Addon-Archive"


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
    size_bytes: int | None
    action_count: int = 0
    resolution: str = ""
    archive_version: int = 1
    expanded_size_bytes: int | None = None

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
    size_bytes: int | None
    expanded_size_bytes: int | None = None


def cleanup_modular_pack_staging(
    addon_root: Path, music_packs_root: Path, *, settings: InstallSettingsState | None = None,
    remove_temp: bool = True, only: frozenset[Path] | None = None,
    rolled_back_absent: set[Path] | None = None,
) -> frozenset[Path]:
    """Clean interrupted modular installs while retaining their only rollback copy."""
    blocked: set[Path] = set()

    def cleanup(root: Path, manifest_name: str, *, vault: Path | None = None) -> None:
        def validate_successor(target: Path) -> bool:
            info = path_info(target / manifest_name)
            if info is None or not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                return False
            if manifest_name == ADDON_MANIFEST_NAME:
                _validate_addon_candidate(target, root.name, target.name)
                return True
            return bool(load_builtin_music_library(target))

        unresolved = recover_pack_install_journals(
            root, settings=settings, validate_successor=validate_successor, busy=_pack_swap_busy, vault=vault, only=only,
            rolled_back_absent=rolled_back_absent,
        )
        blocked.update(unresolved)
        if remove_temp and only is None and not unresolved:
            cleanup_pack_staging(root, can_retire=lambda _backup, _target: False, remove_temp=True)

    if only is None or any(path.parent == music_packs_root for path in only):
        cleanup(music_packs_root, BUILTIN_MUSIC_CATALOG_NAME)
    if only is not None:
        for root in {path.parent for path in only if path.parent.parent == addon_root}:
            cleanup(root, ADDON_MANIFEST_NAME, vault=addon_root.parent / ".desktop-companion-preserved")
        return frozenset(blocked)
    try:
        pet_dirs = list(checked_directory(addon_root).iterdir())
    except FileNotFoundError:
        return frozenset(blocked)
    except (OSError, ValueError) as error:
        _LOGGER.warning("Could not inspect addon staging in %s: %s", addon_root, error)
        return frozenset(blocked | {addon_root})
    for pet_dir in pet_dirs:
        if is_valid_pet_id(pet_dir.name):
            cleanup(pet_dir, ADDON_MANIFEST_NAME, vault=addon_root.parent / ".desktop-companion-preserved")
    return frozenset(blocked)


def _safe_extract_modular_zip(
    zip_path: Path,
    dest_dir: Path,
    expected_root_name: str,
    required_manifest: str,
    *,
    pack_name: str,
    cancel_event: threading.Event | None = None,
    large_addon: bool = False,
    existing_dir: Path | None = None,
    expanded_size_bytes: int | None = None,
) -> Path:
    stage_root = contained_path(dest_dir, expected_root_name)

    def check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消下载。")

    safe_extract_zip(
        zip_path,
        stage_root,
        max_entries=_MAX_ADDON_ENTRIES if large_addon else _MAX_MODULAR_ENTRIES,
        max_bytes=_MAX_ADDON_PACK_BYTES if large_addon else _MAX_MODULAR_PACK_BYTES,
        max_member_bytes=_MAX_ADDON_MEMBER_BYTES if large_addon else None,
        existing_dir=existing_dir,
        expected_expanded_size=expanded_size_bytes,
        root_name=expected_root_name,
        flat=True,
        strip_each_root=True,
        forbidden_names=(_RECEIPT_NAME,),
        check_cancelled=check_cancelled,
        label=pack_name,
    )
    if not (stage_root / required_manifest).is_file():
        raise ValueError(f"{pack_name}缺少核心清单文件 {required_manifest}。")
    return stage_root


def _download_verify_and_swap(
    *,
    download_url: str,
    sha256: str,
    size_bytes: int | None,
    target_dir: Path,
    expected_root_name: str,
    required_manifest: str,
    validator: Callable[[Path], None],
    pack_name: str,
    server_url: str | None = None,
    timeout: float = 30.0,
    progress_cb: Callable[[int, int | None], None] | None = None,
    phase_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    file_access: PackFileAccess | None = None,
    defer_commit: bool = False,
    installing_pet: str | None = None,
    large_addon: bool = False,
    expanded_size_bytes: int | None = None,
    vault: Path | None = None,
) -> Path | PackInstallTransaction:
    if not _is_valid_sha256(sha256):
        raise ValueError(f"{pack_name}校验值格式无效。")
    checked_url = _validate_http_url(download_url, pack_name=pack_name)
    if server_url is not None:
        checked_url = catalog_http_url(server_url, checked_url, pack_name=pack_name)
    limit = _MAX_ADDON_PACK_BYTES if large_addon else _MAX_MODULAR_PACK_BYTES
    size_bytes = download_size(size_bytes)
    if size_bytes is not None and size_bytes > limit:
        raise ValueError(f"{pack_name}超过下载大小上限。")
    if expanded_size_bytes is not None and expanded_size_bytes > limit:
        raise ValueError(f"{pack_name}超过解压大小上限。")

    def check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消下载。")

    with _PACK_INSTALL_LOCK:
        check_cancelled()
        target_dir = contained_path(target_dir.parent, expected_root_name)
        parent = checked_directory(target_dir.parent, create=True)
        tmp_dir = checked_directory(parent / ".tmp", create=True)
        token = uuid4().hex[:10]
        staging_dir = contained_path(tmp_dir, f"{expected_root_name}-{token}")
        staging_dir.mkdir()
        staging_identity = _directory_identity(staging_dir)
    part_path = staging_dir / "pack.zip.part"
    report_progress = throttled_download_progress(progress_cb)

    try:
        if phase_cb is not None:
            phase_cb("downloading")
        check_cancelled()
        report_progress(0, size_bytes)
        req = Request(checked_url, headers={"User-Agent": _USER_AGENT})
        with urlopen(req, timeout=timeout) as resp, part_path.open("xb") as out:
            downloaded, actual_sha = stream_download(
                resp,
                out,
                expected_size=size_bytes,
                max_bytes=limit,
                progress_cb=report_progress,
                check_cancelled=check_cancelled,
                disk_path=staging_dir,
                chunk_size=_CHUNK_BYTES,
                label=pack_name,
            )
        if downloaded <= 0:
            raise RuntimeError(f"下载的{pack_name}为空。")
        report_progress(downloaded, downloaded)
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
            large_addon=large_addon,
            existing_dir=target_dir,
            expanded_size_bytes=expanded_size_bytes,
        )
        validator(staged_pack)
        content_sha256, installed_size = pack_content_digest(staged_pack, check_cancelled)
        receipt_data: dict[str, str | int] = {
            "sha256": actual_sha, "size_bytes": downloaded, "installed_size_bytes": installed_size,
        }
        target_dir = contained_path(parent, expected_root_name)
        transaction = PackInstallTransaction.swap(
            target_dir, staged_pack, receipt_data, file_access, None, content_sha256=content_sha256,
            vault=vault, check_cancelled=check_cancelled, commit=not defer_commit,
            handoff=(lambda: file_access.changing(
                target_dir, cancel_event, installing_pet=installing_pet,
            )) if file_access is not None else None,
        )
        return transaction if defer_commit else target_dir
    finally:
        _discard_pack_staging(staging_dir, staging_identity)


def _fetch_modular_catalog(
    server_url: str, endpoint: str, pack_name: str, timeout: float, *,
    public_keys: Mapping[str, str] | None, require_signature: bool,
) -> tuple[str, list[object], int]:
    base = _validate_http_url(server_url, pack_name=pack_name).rstrip("/")
    url = _validate_http_url(f"{base}/api/v1/{endpoint}", pack_name=pack_name)
    headers = {"User-Agent": _USER_AGENT}
    if endpoint == "addon-packs":
        headers[_ADDON_ARCHIVE_HEADER] = "2"
    req = Request(url, headers=headers)
    try:
        with urlopen(req, timeout=timeout) as resp:
            source = response_http_url(resp, url)
            data = read_bounded(resp, _MAX_CATALOG_BYTES, label=f"{pack_name}列表", error_type=RuntimeError)
    except HTTPError as err:
        if err.code == 404 and not require_signature:
            return url, [], 1
        raise RuntimeError(f"获取{pack_name}列表失败（HTTP {err.code}）。") from err
    except (URLError, TimeoutError, OSError) as err:
        raise RuntimeError(f"无法连接服务器：{err}") from err
    payload = verified_catalog(data, endpoint, public_keys=public_keys, require_signature=require_signature)
    rows = payload.get("packs")
    version = payload.get("addon_archive_version")
    archive_version = 2 if endpoint == "addon-packs" and type(version) is int and version == 2 else 1
    return source, rows if isinstance(rows, list) else [], archive_version


def _catalog_download_url(base: str, value: object) -> str:
    return catalog_http_url(base, value)


def fetch_addon_pack_catalog(
    server_url: str, *, timeout: float = 10.0,
    public_keys: Mapping[str, str] | None = None, require_signature: bool | None = None,
) -> tuple[AddonPackEntry, ...]:
    base, rows, archive_version = _fetch_modular_catalog(
        server_url, "addon-packs", "扩展资源包", timeout,
        public_keys=public_keys, require_signature=catalog_signature_required(require_signature),
    )
    limit = _MAX_ADDON_PACK_BYTES if archive_version == 2 else _MAX_MODULAR_PACK_BYTES
    entries: list[AddonPackEntry] = []
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        pet_id = str(raw.get("pet_id") or "").strip()
        addon_id = str(raw.get("addon_id") or "").strip()
        sha = str(raw.get("sha256") or "").strip().lower()
        if not is_valid_pet_id(pet_id) or not is_valid_addon_id(addon_id) or not _is_valid_sha256(sha):
            continue
        try:
            dl = _catalog_download_url(base, raw.get("download_url"))
            size = download_size(raw.get("size_bytes"))
            expanded_size = download_size(raw.get("expanded_size_bytes"))
            action_count = max(0, int(raw.get("action_count") or 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if any(value is not None and value > limit for value in (size, expanded_size)):
            continue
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
                size_bytes=size,
                action_count=action_count,
                resolution=str(raw.get("resolution") or "").strip(),
                archive_version=archive_version,
                expanded_size_bytes=expanded_size,
            )
        )
    return tuple(entries)


def fetch_music_pack_catalog(
    server_url: str, *, timeout: float = 10.0,
    public_keys: Mapping[str, str] | None = None, require_signature: bool | None = None,
) -> tuple[MusicPackEntry, ...]:
    base, rows, _ = _fetch_modular_catalog(
        server_url, "music-packs", "音乐资源包", timeout,
        public_keys=public_keys, require_signature=catalog_signature_required(require_signature),
    )
    entries: list[MusicPackEntry] = []
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        pack_id = str(raw.get("pack_id") or "").strip()
        sha = str(raw.get("sha256") or "").strip().lower()
        if not is_valid_addon_id(pack_id) or not _is_valid_sha256(sha):
            continue
        try:
            dl = _catalog_download_url(base, raw.get("download_url"))
            size = download_size(raw.get("size_bytes"))
            expanded_size = download_size(raw.get("expanded_size_bytes"))
            track_count = max(0, int(raw.get("track_count") or 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if any(value is not None and value > _MAX_MODULAR_PACK_BYTES for value in (size, expanded_size)):
            continue
        entries.append(
            MusicPackEntry(
                pack_id=pack_id,
                display_name=str(raw.get("display_name") or pack_id).strip(),
                version=str(raw.get("version") or "1.0.0").strip(),
                description=str(raw.get("description") or "").strip(),
                track_count=track_count,
                filename=str(raw.get("filename") or f"{pack_id}.zip").strip(),
                download_url=dl,
                sha256=sha,
                size_bytes=size,
                expanded_size_bytes=expanded_size,
            )
        )
    return tuple(entries)


def _validate_addon_candidate(directory: Path, pet_id: str, addon_id: str) -> None:
    raw = read_addon_metadata(directory)
    if raw.get("petId") != pet_id or raw.get("addonId") != addon_id:
        raise ValueError("扩展包清单与目标角色/ID 不匹配。")
    _inspect_atlas_headers(_parse_atlases(raw.get("atlases"), directory))


def download_and_install_addon_pack(
    entry: AddonPackEntry,
    addon_root: Path,
    *,
    server_url: str | None = None,
    progress_cb: Callable[[int, int | None], None] | None = None,
    phase_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    file_access: PackFileAccess | None = None,
    defer_commit: bool = False,
) -> Path | PackInstallTransaction:
    if not is_valid_pet_id(entry.pet_id) or not is_valid_addon_id(entry.addon_id):
        raise ValueError("扩展包角色/ID 无效。")
    target = contained_path(addon_root, entry.pet_id, entry.addon_id)

    return _download_verify_and_swap(
        download_url=entry.download_url,
        sha256=entry.sha256,
        size_bytes=entry.size_bytes,
        target_dir=target,
        expected_root_name=entry.addon_id,
        required_manifest=ADDON_MANIFEST_NAME,
        validator=lambda staged: _validate_addon_candidate(staged, entry.pet_id, entry.addon_id),
        pack_name=f"扩展包「{entry.display_name}」",
        server_url=server_url,
        progress_cb=progress_cb,
        phase_cb=phase_cb,
        cancel_event=cancel_event,
        file_access=file_access,
        defer_commit=defer_commit,
        installing_pet=entry.pet_id if defer_commit else None,
        large_addon=entry.archive_version == 2,
        expanded_size_bytes=entry.expanded_size_bytes,
        vault=addon_root.parent / ".desktop-companion-preserved",
    )


def download_and_install_music_pack(
    entry: MusicPackEntry,
    music_packs_root: Path,
    *,
    server_url: str | None = None,
    progress_cb: Callable[[int, int | None], None] | None = None,
    phase_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    file_access: PackFileAccess | None = None,
) -> Path:
    if not is_valid_addon_id(entry.pack_id):
        raise ValueError("音乐包 ID 无效。")
    target = contained_path(music_packs_root, entry.pack_id)

    def _validate(staged: Path) -> None:
        tracks = load_builtin_music_library(staged)
        if not tracks:
            raise ValueError("音乐包内未找到有效音轨。")

    return _download_verify_and_swap(
        download_url=entry.download_url,
        sha256=entry.sha256,
        size_bytes=entry.size_bytes,
        target_dir=target,
        expected_root_name=entry.pack_id,
        required_manifest=BUILTIN_MUSIC_CATALOG_NAME,
        validator=_validate,
        pack_name=f"音乐包「{entry.display_name}」",
        server_url=server_url,
        progress_cb=progress_cb,
        phase_cb=phase_cb,
        cancel_event=cancel_event,
        file_access=file_access,
        expanded_size_bytes=entry.expanded_size_bytes,
    )


class AddonPackController(_PackController):
    """Non-blocking Qt controller for modular per-pet addon packs (e.g. widescreen spells)."""

    _catalog_id = "key"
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
        self.install_verifier: Callable[[str, str, PackInstallTransaction], None] | None = None
        self._verified_installs: set[str] = set()
        self.storage_switch_in_progress: Callable[[], bool] = lambda: False
        self.confirm_large_install: ConfirmLargeInstall | None = None
        self._logger = logger or _LOGGER

        self._catalog: tuple[AddonPackEntry, ...] = ()
        self._active_entries: dict[str, AddonPackEntry] = {}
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
        self.invalidate_installed_state()
        self.stateChanged.emit()

    def pack_dir(self, pet_id: str, addon_id: str) -> Path:
        return self.addon_root / pet_id / addon_id

    def is_installed(self, pet_id: str, addon_id: str) -> bool:
        return self._installed.available(self.pack_dir(pet_id, addon_id), ADDON_MANIFEST_NAME)

    def installed_size_bytes(self, pet_id: str, addon_id: str) -> int:
        if not self.is_installed(pet_id, addon_id):
            return 0
        return self._installed.size(self.pack_dir(pet_id, addon_id))

    def has_update(self, entry: AddonPackEntry) -> bool:
        if not self.is_installed(entry.pet_id, entry.addon_id):
            return False
        return self._installed.has_update(self.pack_dir(entry.pet_id, entry.addon_id), entry.sha256)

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
        by_key: dict[str, AddonPackEntry] = self._entries_by_id.copy()
        # An in-flight download can outlive the catalog that offered it.
        by_key.update(self._active_entries)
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
                        size_bytes=self._installed.size(adir) or None,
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
        if self._stopped:
            return

        def worker() -> None:
            try:
                entries = self._fetch_catalog(self.server_url)
            except Exception as err:
                if not self._stopped:
                    self._catalogFinished.emit(False, (), str(err), silent)
            else:
                if not self._stopped:
                    self._catalogFinished.emit(True, entries, "", silent)

        try:
            threading.Thread(target=worker, daemon=True, name="addon-pack-catalog").start()
        except RuntimeError as error:
            self._on_catalog_finished(False, (), str(error) or "无法启动下载线程，请重试。", False)

    def _on_catalog_finished(self, ok: bool, entries: object, error: str, silent: bool) -> None:
        if self._stopped:
            return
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

        def resolve() -> InstallRequest[AddonPackEntry] | None:
            if self._stopped or key in self._cancels or self.storage_switch_in_progress():
                return None
            entry = self._entries_by_id.get(key)
            if entry is None or not entry.download_url:
                self._tasks[key] = HdPackTaskState(phase="error", message="云端目录暂未发布该扩展包。")
                self.stateChanged.emit()
                return None
            installed = self._installed.available(self.pack_dir(pet_id, addon_id), ADDON_MANIFEST_NAME, fresh=True)
            return InstallRequest(self.addon_root, entry, entry.size_bytes, installed)

        request = confirm_install_request(
            resolve, self.confirm_large_install, lambda: self.start_download(pet_id, addon_id),
        )
        if request is None:
            return
        root, entry, is_update = request.root, request.entry, request.is_update
        cancel_ev = threading.Event()
        self._cancels[key] = cancel_ev
        self._active_entries[key] = entry
        self._tasks[key] = HdPackTaskState(
            phase="downloading",
            bytes_total=entry.size_bytes,
            message="正在连接服务器…",
            is_update=is_update,
        )
        self.stateChanged.emit()
        if self._stopped:
            return

        def report_progress(downloaded: int, total: int) -> None:
            if not self._stopped:
                self._taskProgress.emit(key, downloaded, total)

        def report_phase(phase: str) -> None:
            if not self._stopped:
                self._taskPhase.emit(key, phase)

        def worker() -> None:
            ok, error, cancelled = False, "", False
            try:
                verify = self.install_verifier
                access = self.file_access
                defer = verify is not None and access is not None and self._install_pack is download_and_install_addon_pack
                result = self._install_pack(
                    entry,
                    root,
                    server_url=self.server_url,
                    progress_cb=report_progress,
                    phase_cb=report_phase,
                    cancel_event=cancel_ev,
                    file_access=access,
                    **({"defer_commit": True} if defer else {}),
                )
                if isinstance(result, PackInstallTransaction):
                    assert access is not None and verify is not None
                    access.verify_install(
                        result, lambda: verify(pet_id, addon_id, result), cancel_ev,
                        lambda: self._verified_installs.add(key),
                    )
                ok = True
            except DownloadCancelledError:
                cancelled = True
            except Exception as err:
                error = str(err)
            if not self._stopped:
                self._taskFinished.emit(key, ok, error, cancelled)

        try:
            threading.Thread(target=worker, daemon=True, name=f"addon-dl-{pet_id}-{addon_id}").start()
        except RuntimeError as error:
            self._on_task_finished(key, False, str(error), False)

    def cancel_download(self, pet_id: str, addon_id: str) -> None:
        ev = self._cancels.get(f"{pet_id}/{addon_id}")
        if ev is not None:
            ev.set()

    def remove_pack(self, pet_id: str, addon_id: str) -> bool:
        if self._stopped or not is_valid_pet_id(pet_id) or not is_valid_addon_id(addon_id):
            return False
        key = f"{pet_id}/{addon_id}"
        if key in self._cancels or self.storage_switch_in_progress():
            return False
        try:
            target = contained_path(self.addon_root, pet_id, addon_id)
            check = PackRemovalCheck.capture(target, ADDON_MANIFEST_NAME)
            access = self.file_access.changing(target, None) if self.file_access is not None else nullcontext()
            with access as change, _PACK_INSTALL_LOCK:
                target = contained_path(self.addon_root, pet_id, addon_id)
                if _pack_swap_busy(target):
                    raise OSError("资源包正在验证，请稍后重试。")
                with quarantine_pack_directories((target,), checks={target: check}):
                    pass
                if change is not None:
                    change.outcome = "committed"
                    change.committed = True
                try:
                    target.parent.rmdir()
                except OSError:
                    pass
        except (OSError, ValueError) as err:
            self._tasks[key] = HdPackTaskState(phase="error", message=f"删除扩展包失败：{err}")
            self.stateChanged.emit()
            return False
        self.record_pack_removed(pet_id, addon_id)
        return True

    def record_pack_removed(self, pet_id: str, addon_id: str, *, emit_removed: bool = True) -> None:
        self.invalidate_installed_state()
        key = f"{pet_id}/{addon_id}"
        self._tasks.pop(key, None)
        if emit_removed:
            self.packRemoved.emit(pet_id, addon_id)
        self.stateChanged.emit()

    def _on_task_progress(self, key: str, downloaded: object, total: object) -> None:
        if self._stopped:
            return
        cur = self._tasks.get(key)
        if cur is None or cur.phase != "downloading":
            return
        dl = int(downloaded or 0)
        tot = download_size(total) or cur.bytes_total
        msg = f"正在下载… {format_size(dl)} / {format_size(tot)}" if tot is not None else f"正在下载… {format_size(dl)}"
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
        if self._stopped or key not in self._cancels:
            return
        cur = self._tasks.get(key, HdPackTaskState())
        if phase == cur.phase:
            return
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
        self.invalidate_installed_state()
        if self._stopped or self._cancels.pop(key, None) is None:
            return
        self._active_entries.pop(key, None)
        pet_id, _, addon_id = key.partition("/")
        if ok:
            self._tasks.pop(key, None)
            try:
                self.packInstalled.emit(pet_id, addon_id)
            finally:
                self._verified_installs.discard(key)
        elif cancelled:
            self._tasks.pop(key, None)
        else:
            self._tasks[key] = HdPackTaskState(phase="error", message=error or "下载失败。")
        if not self._stopped:
            self.stateChanged.emit()

    def install_was_verified(self, pet_id: str, addon_id: str) -> bool:
        return f"{pet_id}/{addon_id}" in self._verified_installs

    def stop(self) -> None:
        self._stopped = True
        for key, ev in self._cancels.items():
            ev.set()
            self._tasks.pop(key, None)
        self._cancels.clear()
        self._active_entries.clear()
        self._catalog_loading = False
        self._progress_key = None

    def shutdown(self) -> None:
        self.stop()


class MusicPackController(_PackController):
    """Non-blocking Qt controller for optional standalone official music packs."""

    _catalog_id = "pack_id"
    stateChanged = Signal()
    packInstalled = Signal(str)  # pack_id
    packRemoved = Signal(str)
    _removalFinished = Signal(str, str)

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
        self._removalFinished.connect(self._finish_removal, Qt.ConnectionType.QueuedConnection)
        self._fetch_catalog = catalog_fetcher or fetch_music_pack_catalog
        self._install_pack = installer or download_and_install_music_pack
        self.file_access: PackFileAccess | None = None
        self.storage_switch_in_progress: Callable[[], bool] = lambda: False
        self.confirm_large_install: ConfirmLargeInstall | None = None
        self._logger = logger or _LOGGER

        self._catalog: tuple[MusicPackEntry, ...] = ()
        self._active_entries: dict[str, MusicPackEntry] = {}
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
        self.invalidate_installed_state()
        self.stateChanged.emit()

    def pack_dir(self, pack_id: str) -> Path:
        return self.music_packs_root / pack_id

    def is_installed(self, pack_id: str) -> bool:
        return self._installed.available(self.pack_dir(pack_id), BUILTIN_MUSIC_CATALOG_NAME)

    def installed_size_bytes(self, pack_id: str) -> int:
        if not self.is_installed(pack_id):
            return 0
        return self._installed.size(self.pack_dir(pack_id))

    def has_update(self, entry: MusicPackEntry) -> bool:
        if not self.is_installed(entry.pack_id):
            return False
        return self._installed.has_update(self.pack_dir(entry.pack_id), entry.sha256)

    def updatable_keys(self) -> tuple[str, ...]:
        return tuple(e.pack_id for e in self._catalog if self.has_update(e))

    def task_for(self, pack_id: str) -> HdPackTaskState:
        return self._tasks.get(pack_id, HdPackTaskState())

    def task_for_key(self, key: str) -> HdPackTaskState:
        return self.task_for(key)

    def all_known_entries(self) -> tuple[MusicPackEntry, ...]:
        """Union of cloud catalog entries + locally installed music packs (works offline too)."""
        by_id: dict[str, MusicPackEntry] = self._entries_by_id.copy()
        by_id.update(self._active_entries)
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
                    size_bytes=self._installed.size(pdir) or None,
                )
        return tuple(by_id.values())

    def refresh_catalog(self, *, silent: bool = False) -> None:
        if self._catalog_loading or self._stopped:
            return
        self._catalog_loading = True
        if not silent:
            self._catalog_error = ""
        self.stateChanged.emit()
        if self._stopped:
            return

        def worker() -> None:
            try:
                entries = self._fetch_catalog(self.server_url)
            except Exception as err:
                if not self._stopped:
                    self._catalogFinished.emit(False, (), str(err), silent)
            else:
                if not self._stopped:
                    self._catalogFinished.emit(True, entries, "", silent)

        try:
            threading.Thread(target=worker, daemon=True, name="music-pack-catalog").start()
        except RuntimeError as error:
            self._on_catalog_finished(False, (), str(error) or "无法启动下载线程，请重试。", False)

    def _on_catalog_finished(self, ok: bool, entries: object, error: str, silent: bool) -> None:
        if self._stopped:
            return
        self._catalog_loading = False
        if ok:
            self._catalog = tuple(entries) if isinstance(entries, (list, tuple)) else ()
            self._catalog_loaded = True
            self._catalog_error = ""
        elif not silent:
            self._catalog_error = error
        self.stateChanged.emit()

    def start_download(self, pack_id: str) -> None:
        def resolve() -> InstallRequest[MusicPackEntry] | None:
            if self._stopped or pack_id in self._cancels or self.storage_switch_in_progress():
                return None
            entry = self._entries_by_id.get(pack_id)
            if entry is None or not entry.download_url:
                self._tasks[pack_id] = HdPackTaskState(phase="error", message="云端目录暂未发布该音乐包。")
                self.stateChanged.emit()
                return None
            installed = self._installed.available(self.pack_dir(pack_id), BUILTIN_MUSIC_CATALOG_NAME, fresh=True)
            return InstallRequest(self.music_packs_root, entry, entry.size_bytes, installed)

        request = confirm_install_request(resolve, self.confirm_large_install, lambda: self.start_download(pack_id))
        if request is None:
            return
        root, entry, is_update = request.root, request.entry, request.is_update
        cancel_ev = threading.Event()
        self._cancels[pack_id] = cancel_ev
        self._active_entries[pack_id] = entry
        self._tasks[pack_id] = HdPackTaskState(
            phase="downloading",
            bytes_total=entry.size_bytes,
            message="正在连接服务器…",
            is_update=is_update,
        )
        self.stateChanged.emit()
        if self._stopped:
            return

        def report_progress(downloaded: int, total: int) -> None:
            if not self._stopped:
                self._taskProgress.emit(pack_id, downloaded, total)

        def report_phase(phase: str) -> None:
            if not self._stopped:
                self._taskPhase.emit(pack_id, phase)

        def worker() -> None:
            ok, error, cancelled = False, "", False
            try:
                self._install_pack(
                    entry,
                    root,
                    server_url=self.server_url,
                    progress_cb=report_progress,
                    phase_cb=report_phase,
                    cancel_event=cancel_ev,
                    file_access=self.file_access,
                )
                ok = True
            except DownloadCancelledError:
                cancelled = True
            except Exception as err:
                error = str(err)
            if not self._stopped:
                self._taskFinished.emit(pack_id, ok, error, cancelled)

        try:
            threading.Thread(target=worker, daemon=True, name=f"music-dl-{pack_id}").start()
        except RuntimeError as error:
            self._on_task_finished(pack_id, False, str(error), False)

    def cancel_download(self, pack_id: str) -> None:
        ev = self._cancels.get(pack_id)
        if ev is not None:
            ev.set()

    def remove_pack(self, pack_id: str) -> bool:
        if (self._stopped or not is_valid_addon_id(pack_id) or pack_id in self._cancels
                or self.storage_switch_in_progress()):
            return False
        try:
            target = contained_path(self.music_packs_root, pack_id)
            check = PackRemovalCheck.capture(target, BUILTIN_MUSIC_CATALOG_NAME)
        except (OSError, ValueError) as err:
            return self._finish_removal(pack_id, str(err))

        cancel = threading.Event()
        self._cancels[pack_id] = cancel
        file_access = self.file_access

        def remove() -> str:
            try:
                access = file_access.changing(target, cancel) if file_access is not None else nullcontext()
                with access as change, _PACK_INSTALL_LOCK:
                    if cancel.is_set() or _pack_swap_busy(target):
                        raise OSError("资源包正在更新或已取消删除。")
                    with quarantine_pack_directories((target,), checks={target: check}):
                        pass
                    if change is not None:
                        change.committed = True
                        change.outcome = "committed"
            except Exception as error:
                return str(error) or type(error).__name__
            return ""

        if file_access is None:
            return self._finish_removal(pack_id, remove())

        def worker() -> None:
            error = remove()
            if not self._stopped:
                # Queue one GUI emission. Otherwise the queued finish slot can
                # publish packRemoved before other observers receive the result.
                QTimer.singleShot(0, self, lambda: self._removalFinished.emit(pack_id, error))

        try:
            threading.Thread(target=worker, name=f"music-remove-{pack_id}", daemon=True).start()
        except Exception as error:
            return self._finish_removal(pack_id, str(error) or type(error).__name__)
        return True

    def _finish_removal(self, pack_id: str, error: str) -> bool:
        self.invalidate_installed_state()
        self._cancels.pop(pack_id, None)
        if self._stopped:
            return False
        if error:
            self._tasks[pack_id] = HdPackTaskState(phase="error", message=f"删除音乐包失败：{error}")
            self.stateChanged.emit()
            return False
        self._tasks.pop(pack_id, None)
        self.packRemoved.emit(pack_id)
        self.stateChanged.emit()
        return True

    def _on_task_progress(self, pack_id: str, downloaded: object, total: object) -> None:
        if self._stopped:
            return
        cur = self._tasks.get(pack_id)
        if cur is None or cur.phase != "downloading":
            return
        dl = int(downloaded or 0)
        tot = download_size(total) or cur.bytes_total
        msg = f"正在下载… {format_size(dl)} / {format_size(tot)}" if tot is not None else f"正在下载… {format_size(dl)}"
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
        if self._stopped or pack_id not in self._cancels:
            return
        cur = self._tasks.get(pack_id, HdPackTaskState())
        if phase == cur.phase:
            return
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
        self.invalidate_installed_state()
        if self._stopped or self._cancels.pop(pack_id, None) is None:
            return
        self._active_entries.pop(pack_id, None)
        if ok:
            self._tasks.pop(pack_id, None)
            self.packInstalled.emit(pack_id)
        elif cancelled:
            self._tasks.pop(pack_id, None)
        else:
            self._tasks[pack_id] = HdPackTaskState(phase="error", message=error or "下载失败。")
        if not self._stopped:
            self.stateChanged.emit()

    def stop(self) -> None:
        self._stopped = True
        for key, ev in self._cancels.items():
            ev.set()
            self._tasks.pop(key, None)
        self._cancels.clear()
        self._active_entries.clear()
        self._catalog_loading = False
        self._progress_key = None

    def shutdown(self) -> None:
        self.stop()
