"""Custom pet pack storage resolution, disk accounting, and safe live migration."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import threading
import time
from uuid import uuid4

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

from ._migration_retirement import file_identity, reject_named_streams, retire_verified_file
from ._pack_archive_io import inspect_pack_recovery_artifacts, valid_install_transaction_id
from ._pet_pack_files import _MANIFEST_NAME, is_valid_pet_id
from ._predecessor import prepare_predecessor, retire_predecessor, verify_predecessor, verify_predecessor_identity
from .hd_pack_service import PackFileAccess, PackFileChange, _PACK_INSTALL_LOCK


from .addon_pack import ADDON_MANIFEST_NAME, is_valid_addon_id
from .music_pack import BUILTIN_MUSIC_CATALOG_NAME

_LOGGER = logging.getLogger(__name__)
STORAGE_SUBDIRS = ("pets", "hd-packs", "uhd-packs", "addon-packs", "music-packs")
_WALLPAPER_SUBDIR = "wallpapers"
_PRESERVED_SUBDIR = ".desktop-companion-preserved"
_WALLPAPER_OBJECT_NAME = re.compile(r"([0-9a-f]{64})\.(?:png|jpg|jpeg|webp)")
_COPY_CHUNK_BYTES = 256 * 1024
_FREE_SPACE_MARGIN_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class StorageResolution:
    """Resolved active storage root and optional non-destructive fallback notice."""

    configured_dir: str
    active_root: Path
    default_root: Path
    is_custom: bool
    fallback_reason: str = ""

    @property
    def user_pets_root(self) -> Path:
        return self.active_root / "pets"

    @property
    def hd_root(self) -> Path:
        return self.active_root / "hd-packs"

    @property
    def uhd_root(self) -> Path:
        return self.active_root / "uhd-packs"

    @property
    def addon_root(self) -> Path:
        return self.active_root / "addon-packs"

    @property
    def music_packs_root(self) -> Path:
        return self.active_root / "music-packs"

    @property
    def wallpapers_root(self) -> Path:
        return self.active_root / _WALLPAPER_SUBDIR


@dataclass(frozen=True, slots=True)
class StorageUsage:
    """Disk usage summary for installed packs and the wallpaper cache."""

    total_bytes: int = 0
    standard_bytes: int = 0
    hd_bytes: int = 0
    uhd_bytes: int = 0
    pack_count: int = 0
    addon_bytes: int = 0
    music_bytes: int = 0
    wallpaper_bytes: int = 0
    incomplete: bool = False
    failed_categories: int = 0


@dataclass(frozen=True, slots=True)
class StorageMigrationState:
    """UI-observable state for live storage relocation."""

    phase: str = "idle"  # idle | copying | switching | cleaning | done | error
    bytes_copied: int = 0
    bytes_total: int = 0
    message: str = ""
    target_root: Path | None = None
    migrate_existing: bool = False


def format_storage_size(num_bytes: int) -> str:
    """Human-readable disk size supporting B, KB, MB, and GB."""
    size = max(0, int(num_bytes))
    if size == 0:
        return "0 B"
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{size / (1024 * 1024 * 1024):.2f} GB"


def format_usage_total(usage: StorageUsage, previous: StorageUsage | None = None) -> str:
    size = format_storage_size(usage.total_bytes)
    if not usage.incomplete:
        return size
    previous_text = f"，上次完整统计 {format_storage_size(previous.total_bytes)}" if previous else ""
    return f"至少 {size}（{usage.failed_categories} 类资源未能完整读取{previous_text}）"


def _is_reparse_point(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return bool(
        stat.S_ISLNK(info.st_mode)
        or (getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    )


def _has_reparse_ancestor(path: Path) -> bool:
    for candidate in (*reversed(path.parents), path):
        if _is_reparse_point(candidate):
            return True
    return False


def _paths_overlap(left: Path, right: Path) -> bool:
    try:
        a = left.resolve()
        b = right.resolve()
    except OSError:
        a = left.absolute()
        b = right.absolute()
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def _normalize_storage_path(raw: str | Path) -> Path | None:
    text = str(raw or "").strip()
    if not text or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return None
    try:
        candidate = Path(text)
    except ValueError:
        return None
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None
    return candidate


def _anchor_exists(path: Path) -> bool:
    anchor = path.anchor
    if not anchor:
        return False
    try:
        return Path(anchor).exists()
    except OSError:
        return False


def _probe_writable_directory(directory: Path) -> bool:
    created = False
    probe_file: Path | None = None
    try:
        if not directory.exists():
            directory.mkdir(parents=True, exist_ok=True)
            created = True
        if not directory.is_dir() or _is_reparse_point(directory):
            return False
        probe_file = directory / f".dc-write-probe-{uuid4().hex[:8]}.tmp"
        probe_file.write_bytes(b"ok")
        probe_file.unlink(missing_ok=True)
        return True
    except OSError:
        return False
    finally:
        if probe_file is not None:
            try:
                probe_file.unlink(missing_ok=True)
            except OSError:
                pass
        if created:
            try:
                if directory.is_dir() and not any(directory.iterdir()):
                    directory.rmdir()
            except OSError:
                pass


def resolve_pack_storage(
    configured_dir: str,
    default_root: Path,
    *,
    forbidden_roots: Iterable[Path] = (),
) -> StorageResolution:
    """Resolve active pack root at startup, falling back safely if a custom drive is offline."""
    default_resolved = Path(default_root).resolve()
    raw = (configured_dir or "").strip()
    if not raw:
        return StorageResolution(
            configured_dir="",
            active_root=default_resolved,
            default_root=default_resolved,
            is_custom=False,
        )

    candidate = _normalize_storage_path(raw)
    if candidate is None:
        return StorageResolution(
            configured_dir=raw,
            active_root=default_resolved,
            default_root=default_resolved,
            is_custom=False,
            fallback_reason=f"自定义存储路径「{raw}」格式无效，已临时回退到默认目录与内置拾遗，您的微调配置已保留。",
        )

    if not _anchor_exists(candidate):
        return StorageResolution(
            configured_dir=raw,
            active_root=default_resolved,
            default_root=default_resolved,
            is_custom=False,
            fallback_reason=(
                f"自定义存储路径「{candidate}」所在磁盘当前不可用（如移动硬盘未接入），"
                "已临时回退到默认目录与内置拾遗，不会丢失您的灵伴微调配置。"
            ),
        )

    if _has_reparse_ancestor(candidate):
        return StorageResolution(
            configured_dir=raw,
            active_root=default_resolved,
            default_root=default_resolved,
            is_custom=False,
            fallback_reason=f"自定义存储路径「{candidate}」包含符号链接或目录联接，已临时回退到默认目录。",
        )

    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = candidate.absolute()

    for forbidden in forbidden_roots:
        if _paths_overlap(resolved, forbidden):
            return StorageResolution(
                configured_dir=raw,
                active_root=default_resolved,
                default_root=default_resolved,
                is_custom=False,
                fallback_reason=f"自定义存储路径「{candidate}」与程序安装或缓存目录重叠，已临时回退到默认目录。",
            )

    if resolved == default_resolved:
        return StorageResolution(
            configured_dir="",
            active_root=default_resolved,
            default_root=default_resolved,
            is_custom=False,
        )

    try:
        if candidate.exists() and not candidate.is_dir():
            raise OSError("target is not a directory")
        candidate.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _LOGGER.warning("Custom pack storage %s unavailable at startup: %s", candidate, exc)
        return StorageResolution(
            configured_dir=raw,
            active_root=default_resolved,
            default_root=default_resolved,
            is_custom=False,
            fallback_reason=(
                f"自定义存储路径「{candidate}」暂时无法访问，已临时回退到默认目录与内置拾遗，不会丢失您的灵伴微调配置。"
            ),
        )

    return StorageResolution(
        configured_dir=str(resolved),
        active_root=resolved,
        default_root=default_resolved,
        is_custom=True,
    )


def validate_target_storage_dir(
    target: Path,
    current_root: Path,
    *,
    forbidden_roots: Iterable[Path] = (),
    required_bytes: int = 0,
) -> Path:
    """Validate a user-chosen destination directory before migrating or switching."""
    normalized = _normalize_storage_path(target)
    if normalized is None:
        raise ValueError("请选择有效的本地绝对目录路径。")
    if not _anchor_exists(normalized):
        raise ValueError(f"目标磁盘「{normalized.anchor}」当前不可用。")
    if _has_reparse_ancestor(normalized):
        raise ValueError("存储路径不能包含符号链接或目录联接。")
    if normalized.exists() and not normalized.is_dir():
        raise ValueError("所选路径不是有效文件夹。")

    resolved = normalized.resolve()
    current_resolved = Path(current_root).resolve()
    if resolved == current_resolved:
        raise ValueError("目标路径与当前存储路径相同，无需更改。")
    if resolved.is_relative_to(current_resolved) or current_resolved.is_relative_to(resolved):
        raise ValueError("新存储路径不能是当前存储路径的子目录或父目录。")

    for forbidden in forbidden_roots:
        if _paths_overlap(resolved, forbidden):
            raise ValueError("存储路径不能与程序安装目录或系统缓存目录重叠。")

    if not _probe_writable_directory(resolved):
        raise ValueError(f"目标目录「{resolved}」不可写，请检查权限或更换位置。")

    if required_bytes > 0:
        try:
            free_bytes = shutil.disk_usage(resolved if resolved.exists() else Path(resolved.anchor)).free
        except OSError:
            free_bytes = None
        needed = required_bytes + _FREE_SPACE_MARGIN_BYTES
        if free_bytes is not None and free_bytes < needed:
            raise ValueError(
                f"目标磁盘剩余空间不足（需要约 {format_storage_size(needed)}，"
                f"当前可用 {format_storage_size(free_bytes)}）。"
            )

    return resolved


def _ordinary_stat(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError(f"资源包含不受支持的符号链接或目录联接：{path}")
    return info


def _check_existing_ancestors(path: Path) -> None:
    for candidate in (*reversed(path.parents), path):
        try:
            _ordinary_stat(candidate)
        except FileNotFoundError:
            return  # Remaining components do not exist yet.


def _raise_walk_error(error: OSError) -> None:
    raise error


def _directories(parent: Path, *, optional: bool = False):
    try:
        info = _ordinary_stat(parent)
    except FileNotFoundError:
        if optional:
            return
        raise
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(str(parent))
    for child in sorted(parent.iterdir()):
        info = _ordinary_stat(child)
        if not child.name.startswith(".") and stat.S_ISDIR(info.st_mode):
            yield child


def _regular_manifest(path: Path) -> bool:
    try:
        return stat.S_ISREG(_ordinary_stat(path).st_mode)
    except FileNotFoundError:
        return False


def _ensure_no_unresolved_installs(root: Path) -> None:
    """A migration cannot detach a candidate from its original journal or rollback copy."""
    for tier in STORAGE_SUBDIRS:
        directory = root / tier
        try:
            _ordinary_stat(directory)
        except FileNotFoundError:
            continue
        namespace = is_valid_pet_id if tier == "addon-packs" else None
        blocked = inspect_pack_recovery_artifacts(directory, child_namespace=namespace)
        if blocked:
            raise ValueError(f"无法确认资源包安装状态，已保留原目录和备份：{min(blocked)}")


def _pack_candidates(tier: Path):
    for child in _directories(tier, optional=True):
        if tier.name == "addon-packs":
            if is_valid_pet_id(child.name):
                for addon in _directories(child):
                    yield addon, is_valid_addon_id(addon.name) and _regular_manifest(addon / ADDON_MANIFEST_NAME)
        elif tier.name == "music-packs":
            yield child, is_valid_addon_id(child.name) and _regular_manifest(child / BUILTIN_MUSIC_CATALOG_NAME)
        else:
            yield child, is_valid_pet_id(child.name) and _regular_manifest(child / _MANIFEST_NAME)


def _walk_pack(pack: Path):
    for root_str, dirs, files in os.walk(pack, followlinks=False, onerror=_raise_walk_error):
        current = Path(root_str)
        yield current, _ordinary_stat(current)
        for name in dirs:
            if not stat.S_ISDIR(_ordinary_stat(current / name).st_mode):
                raise NotADirectoryError(str(current / name))
        for name in files:
            path = current / name
            info = _ordinary_stat(path)
            if not stat.S_ISREG(info.st_mode):
                raise OSError(f"资源不是常规文件：{path}")
            yield path, info


def _wallpaper_cache_files(cache: Path) -> list[tuple[Path, Path, int]]:
    """Enumerate managed objects before the index; fail if their tree cannot be read."""
    try:
        cache_info = _ordinary_stat(cache)
    except FileNotFoundError:
        return []
    if not stat.S_ISDIR(cache_info.st_mode):
        raise NotADirectoryError(str(cache))
    files = []
    objects = cache / "objects"
    try:
        info = _ordinary_stat(objects)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(str(objects))
        for path in sorted(objects.iterdir()):
            info = _ordinary_stat(path)
            if _WALLPAPER_OBJECT_NAME.fullmatch(path.name):
                if not stat.S_ISREG(info.st_mode):
                    raise OSError(f"壁纸缓存文件无效：{path}")
                files.append((path, path.relative_to(cache), info.st_size))
    index = cache / "catalog.json"
    try:
        info = _ordinary_stat(index)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"壁纸缓存文件无效：{index}")
        files.append((index, index.relative_to(cache), info.st_size))
    return files


def measure_storage_usage(root: Path) -> StorageUsage:
    """Measure installed packs and managed wallpaper cache files."""
    sizes = dict.fromkeys((*STORAGE_SUBDIRS, _WALLPAPER_SUBDIR), 0)
    pack_count = failed_categories = 0
    for tier in STORAGE_SUBDIRS:
        try:
            for pack, installed in _pack_candidates(root / tier):
                pack_count += int(installed)
                for _, info in _walk_pack(pack):
                    if stat.S_ISREG(info.st_mode):
                        sizes[tier] += info.st_size
        except OSError:
            failed_categories += 1
    try:
        sizes[_WALLPAPER_SUBDIR] = sum(
            size for _, _, size in _wallpaper_cache_files(root / _WALLPAPER_SUBDIR)
        )
    except (OSError, ValueError):
        failed_categories += 1
    return StorageUsage(
        total_bytes=sum(sizes.values()), standard_bytes=sizes["pets"], hd_bytes=sizes["hd-packs"],
        uhd_bytes=sizes["uhd-packs"], addon_bytes=sizes["addon-packs"], music_bytes=sizes["music-packs"],
        wallpaper_bytes=sizes[_WALLPAPER_SUBDIR], pack_count=pack_count,
        incomplete=bool(failed_categories), failed_categories=failed_categories,
    )


@dataclass(frozen=True, slots=True)
class StorageMeasurement:
    usage: StorageUsage | None
    free_bytes: int | None


class StorageUsageCache(QObject):
    """Share background accounting for the current root and its content revision."""

    changed = Signal()
    _measured = Signal(int, object)

    def __init__(self, root: Path, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.root = root
        self.measurement: StorageMeasurement | None = None
        self.last_complete_usage: StorageUsage | None = None
        self._revision = 0
        self._running = False
        self._requested = False
        self._stopped = False
        self._start_timer = QTimer(self)
        self._start_timer.setSingleShot(True)
        self._start_timer.timeout.connect(self._start_measurement)
        self._measured.connect(self._accept_measurement, Qt.ConnectionType.QueuedConnection)

    def request(self) -> None:
        self._requested = True
        if not self._stopped and not self._running and self.measurement is None:
            self._start_timer.start(0)

    def invalidate(self, root: Path | None = None) -> None:
        if self._stopped:
            return
        if root is not None and root != self.root:
            self.root = root
            self.last_complete_usage = None
        self._revision += 1
        self.measurement = None
        if self._requested:
            self.request()
        self.changed.emit()

    def stop(self) -> None:
        self._stopped = True
        self._start_timer.stop()

    @Slot()
    def _start_measurement(self) -> None:
        root, revision = self.root, self._revision
        self._running = True

        def work() -> None:
            try:
                usage = measure_storage_usage(root)
            except OSError:
                _LOGGER.warning("Could not measure managed resource usage at %s", root, exc_info=True)
                usage = None
            # A new storage root may not have been created yet. Its nearest
            # existing ancestor still reports the free space on that volume.
            free_bytes = None
            for path in (root, *root.parents):
                try:
                    free_bytes = shutil.disk_usage(path).free
                    break
                except FileNotFoundError:
                    continue
                except OSError:
                    break
            try:
                self._measured.emit(revision, StorageMeasurement(usage, free_bytes))
            except RuntimeError:
                # A background scan may finish after the Qt host is destroyed.
                pass

        worker = threading.Thread(target=work, name="DesktopCompanionStorageUsage", daemon=True)
        try:
            worker.start()
        except RuntimeError:
            _LOGGER.warning("Could not start managed resource usage measurement", exc_info=True)
            self._accept_measurement(revision, StorageMeasurement(None, None))

    @Slot(int, object)
    def _accept_measurement(self, revision: int, result: StorageMeasurement) -> None:
        self._running = False
        if self._stopped:
            return
        if revision != self._revision:
            self.request()
            return
        self.measurement = result
        if result.usage is not None and not result.usage.incomplete:
            self.last_complete_usage = result.usage
        self.changed.emit()


@dataclass
class _MigrationInventory:
    packs: list[tuple[str, str, Path]]
    files: dict[Path, os.stat_result]
    directories: dict[Path, tuple[int, int]]


def _migration_inventory(root: Path) -> _MigrationInventory:
    packs = []
    files = {}
    directories = {}

    def directory(path: Path):
        if path != root and path.relative_to(root) not in directories:
            info = _ordinary_stat(path)
            reject_named_streams(path)
            directories[path.relative_to(root)] = info.st_dev, info.st_ino
            directory(path.parent)

    for tier in STORAGE_SUBDIRS:
        base = root / tier
        for pack, installed in _pack_candidates(base):
            if installed:
                packs.append((tier, pack.relative_to(base).as_posix(), pack))
                for path, info in _walk_pack(pack):
                    if stat.S_ISDIR(info.st_mode):
                        directory(path)
                    else:
                        reject_named_streams(path)
                        files[path.relative_to(root)] = info
    for path, _, _ in _wallpaper_cache_files(root / _WALLPAPER_SUBDIR):
        files[path.relative_to(root)] = _ordinary_stat(path)
        reject_named_streams(path)
        directory(path.parent)
    return _MigrationInventory(packs, files, directories)


def _verify_staging(source: Path, staging: Path, inventory: _MigrationInventory,
                    digests: dict[Path, str]) -> None:
    fresh = _migration_inventory(source)
    staged = {path.relative_to(staging): info for path, info in _walk_pack(staging) if path != staging}
    expected = set(inventory.files) | set(inventory.directories)
    if (fresh.files.keys() != inventory.files.keys() or fresh.directories != inventory.directories
            or staged.keys() != expected or fresh.packs != inventory.packs
            or any(not stat.S_ISDIR(staged[path].st_mode) for path in inventory.directories)):
        raise OSError("迁移校验失败，资源清单发生变化。")
    for relative, original in inventory.files.items():
        for root in (source, staging):
            path = root / relative
            with path.open("rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_size != original.st_size
                        or (root == source and file_identity(info) != file_identity(original))
                        or hashlib.file_digest(stream, "sha256").hexdigest() != digests[relative]
                        or file_identity(info) != file_identity(_ordinary_stat(path))):
                    raise OSError(f"迁移校验失败，文件已更改：{relative}")


def _directory_identity(path: Path) -> tuple[int, int, int]:
    _check_existing_ancestors(path)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise OSError(f"无法确认迁移目录身份：{path}")
    return info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", 0)


def _migration_candidate_identity(path: Path) -> tuple[int, int]:
    _check_existing_ancestors(path)
    info = path.stat(follow_symlinks=False)
    if (not info.st_ino or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError(f"无法确认迁移资源身份：{path}")
    # Content edits change size and mtime. NTFS can also inherit the previous
    # occupant's creation time when a file is renamed into its old name.
    return info.st_dev, info.st_ino


@dataclass(frozen=True, slots=True)
class _MigrationDestinations:
    staging_identity: tuple[int, int, int]
    predecessors: dict[Path, dict | None]
    copies: _StagedCopies


@dataclass(slots=True)
class _StagedCopies:
    directories: dict[Path, tuple[int, int, int]] = field(default_factory=dict)
    files: dict[Path, tuple[os.stat_result, str]] = field(default_factory=dict)
    # At most one exclusive writer can be interrupted. Keep its creation
    # identity and the maximum prefix it could have written, even on ENOSPC.
    incomplete: tuple[Path, os.stat_result, int] | None = None

    def mkdir(self, staging: Path, relative: Path) -> None:
        for parent in (*reversed(relative.parents), relative):
            if parent == Path("."):
                continue
            path = staging / parent
            if parent in self.directories:
                if _directory_identity(path) != self.directories[parent]:
                    raise OSError(f"迁移暂存目录已被替换：{path}")
            else:
                path.mkdir()
                self.directories[parent] = _directory_identity(path)


@dataclass(frozen=True, slots=True)
class _MigrationMove:
    destination: Path
    staged: Path
    backup: Path | None
    predecessor: dict | None
    staged_identity: tuple[int, int]


class StorageMigrationController(QObject):
    """Non-blocking background copier + rollback-safe commit coordinator for pack storage."""

    stateChanged = Signal()
    migrationCompleted = Signal(bool, str)

    _progressUpdated = Signal(object, object, str)
    _stagingReady = Signal(object, object, object, object, object, object)
    _readersReady = Signal(object, object)
    _workerFailed = Signal(str)
    _cleanupFinished = Signal(object, str, int)

    def __init__(
        self,
        *,
        commit_callback: Callable[[Path, Path, bool, list[tuple[str, str, Path]], Path | None], None],
        prepare_callback: Callable[[Path, Path], tuple[PackFileChange, ...]] | None = None,
        rollback_callback: Callable[[], None] | None = None,
        file_access: PackFileAccess | None = None,
        downloads_active: Callable[[], bool] = lambda: False,
        logger: logging.Logger | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._commit_callback = commit_callback
        self._prepare_callback = prepare_callback
        self._rollback_callback = rollback_callback
        self.file_access = file_access
        self._downloads_active = downloads_active
        self._logger = logger or _LOGGER
        self.state = StorageMigrationState()
        self._stopped = False
        self._cancel_drain = threading.Event()

        self._progressUpdated.connect(self._on_progress, Qt.ConnectionType.QueuedConnection)
        self._stagingReady.connect(self._on_staging_ready, Qt.ConnectionType.QueuedConnection)
        self._readersReady.connect(self._on_readers_ready, Qt.ConnectionType.QueuedConnection)
        self._workerFailed.connect(self._on_worker_failed, Qt.ConnectionType.QueuedConnection)
        self._cleanupFinished.connect(self._on_cleanup_finished, Qt.ConnectionType.QueuedConnection)

    @property
    def is_busy(self) -> bool:
        return self.state.phase in {"copying", "switching", "cleaning"}

    def stop(self) -> None:
        self._stopped = True
        self._cancel_drain.set()

    def start_switch(
        self,
        source_root: Path,
        target_root: Path,
        *,
        migrate_existing: bool,
    ) -> bool:
        if self._stopped or self.is_busy or self._downloads_active():
            return False
        try:
            _check_existing_ancestors(Path(source_root).absolute())
            _check_existing_ancestors(Path(target_root).absolute())
            source = Path(source_root).resolve()
            target = Path(target_root).resolve()
        except OSError as error:
            self._on_worker_failed(str(error))
            return False
        if migrate_existing and _paths_overlap(source, target):
            return False
        if not migrate_existing:
            self.state = StorageMigrationState(
                phase="switching",
                message="正在切换存储路径…",
                target_root=target,
                migrate_existing=False,
            )
            self.stateChanged.emit()
            self._prepare_commit(source, target, False, [], None)
            return True

        self.state = StorageMigrationState(
            phase="copying",
            message="正在统计待迁移的灵宠资源包…",
            target_root=target,
            migrate_existing=True,
        )
        self.stateChanged.emit()
        worker = threading.Thread(
            target=self._run_stage_copy,
            args=(source, target),
            name="DesktopCompanionStorageMigrate",
            daemon=True,
        )
        try:
            worker.start()
        except RuntimeError as error:
            self._on_worker_failed(str(error))
            return False
        return True

    def _run_stage_copy(self, source: Path, target: Path) -> None:
        staging: Path | None = None
        staging_identity: tuple[int, int, int] | None = None
        copies = _StagedCopies()
        try:
            _ensure_no_unresolved_installs(source)
            _ensure_no_unresolved_installs(target)
            inventory = _migration_inventory(source)
            digests: dict[Path, str] = {}
            if not inventory.files:
                if not self._stopped:
                    self._stagingReady.emit(source, target, inventory, None, digests, None)
                return

            total_bytes = sum(info.st_size for info in inventory.files.values())
            target.mkdir(parents=True, exist_ok=True)
            candidate = target / f".migrate-staging-{uuid4().hex}"
            candidate.mkdir()
            staging = candidate
            staging_identity = _directory_identity(staging)
            for relative in inventory.directories:
                copies.mkdir(staging, relative)

            copied = 0
            last_emit = 0.0
            for relative, info in inventory.files.items():
                hasher = hashlib.sha256()
                with (source / relative).open("rb") as fin, (staging / relative).open("xb") as fout:
                    created = os.fstat(fout.fileno())
                    attempted = 0
                    copies.incomplete = relative, created, attempted
                    if file_identity(info) != file_identity(os.fstat(fin.fileno())):
                        raise OSError(f"迁移校验失败，源文件已被替换：{relative}")
                    while chunk := fin.read(_COPY_CHUNK_BYTES):
                        if self._stopped:
                            raise RuntimeError("应用正在退出，已中止迁移。")
                        attempted += len(chunk)
                        copies.incomplete = relative, created, attempted
                        if fout.write(chunk) != len(chunk):
                            raise OSError(f"迁移写入不完整：{relative}")
                        hasher.update(chunk)
                        copied += len(chunk)
                        now = time.monotonic()
                        if now - last_emit >= 0.08:
                            last_emit = now
                            self._progressUpdated.emit(
                                copied, total_bytes,
                                f"正在迁移资源包：{format_storage_size(copied)} / {format_storage_size(total_bytes)}",
                            )
                    fout.flush()
                    digest = hasher.hexdigest()
                    copies.files[relative] = os.fstat(fout.fileno()), digest
                    copies.incomplete = None
                digests[relative] = digest
                if relative.parts[:2] == (_WALLPAPER_SUBDIR, "objects") and digest != relative.stem:
                    raise OSError(f"迁移校验失败，壁纸缓存摘要不一致：{relative}")
            _verify_staging(source, staging, inventory, digests)
            destinations = self._preserve_destinations(target, staging, inventory.packs, copies=copies)
            if destinations.staging_identity != staging_identity:
                raise OSError(f"迁移暂存目录已被替换：{staging}")

            if self._stopped:
                self._discard_staging(source, staging, staging_identity, copies)
            else:
                self._progressUpdated.emit(
                    total_bytes,
                    total_bytes,
                    f"复制完成（{format_storage_size(total_bytes)}），正在安全切换目录…",
                )
                self._stagingReady.emit(source, target, inventory, staging, digests, destinations)
        except Exception as exc:
            if staging is not None and staging_identity is not None:
                self._discard_staging(source, staging, staging_identity, copies)
            if not self._stopped:
                self._workerFailed.emit(str(exc) or "迁移资源包失败。")

    def _check_cancelled(self) -> None:
        if self._stopped:
            raise RuntimeError("应用正在退出，已中止迁移。")

    def _preserve_destinations(
        self, target: Path, staging: Path, packs: list[tuple[str, str, Path]],
        *, copies: _StagedCopies | None = None,
    ) -> _MigrationDestinations:
        staging_identity = _directory_identity(staging)
        transaction_id = staging.name.removeprefix(".migrate-staging-")
        if not valid_install_transaction_id(transaction_id):
            transaction_id = uuid4().hex
        paths = [Path(tier) / key for tier, key, _ in packs]
        paths.extend(Path(_WALLPAPER_SUBDIR) / relative
                     for _, relative, _ in _wallpaper_cache_files(staging / _WALLPAPER_SUBDIR))
        if copies is None:
            # A pre-staged migration has no copy receipts. Record only the
            # container identities and retain any rejected payloads.
            copies = _StagedCopies()
            for relative in paths:
                for parent in relative.parents:
                    if parent != Path(".") and parent not in copies.directories:
                        copies.directories[parent] = _directory_identity(staging / parent)
        vault = target / _PRESERVED_SUBDIR
        predecessors = {}
        for relative in paths:
            self._check_cancelled()
            predecessors[relative] = prepare_predecessor(
                target / relative, staging / relative, transaction_id, vault=vault,
                check_cancelled=self._check_cancelled,
            )
        return _MigrationDestinations(staging_identity, predecessors, copies)

    def _discard_staging(
        self, source: Path, staging: Path, identity: tuple[int, int, int], copies: _StagedCopies,
    ) -> None:
        try:
            self._retire_staged_copies(source, staging, identity, copies)
        except OSError:
            self._logger.exception("Kept migration staging directory %s", staging)

    def _retire_staged_copies(
        self, source: Path, staging: Path, identity: tuple[int, int, int], copies: _StagedCopies,
    ) -> None:
        def check_path(relative: Path) -> os.stat_result | None:
            self._verify_staging_identity(staging, identity)
            path = staging / relative
            _check_existing_ancestors(path)
            try:
                info = _ordinary_stat(path)
            except FileNotFoundError:
                return None  # The candidate may already have been moved out of staging.
            for parent in relative.parents:
                if parent != Path(".") and _directory_identity(staging / parent) != copies.directories[parent]:
                    raise OSError(f"迁移暂存目录已被替换：{staging / parent}")
            return info

        if copies.incomplete is not None:
            relative, created, attempted = copies.incomplete
            current = check_path(relative)
            if current is not None:
                if (not created.st_ino or not os.path.samestat(created, current)
                        or not stat.S_ISREG(current.st_mode) or current.st_size > attempted):
                    raise OSError(f"迁移暂存文件已被替换：{relative}")
                # A failed write can leave a short prefix. Only discard bytes
                # that still match the source, using the same locked deletion.
                prefix = hashlib.sha256()
                remaining = current.st_size
                if remaining:
                    original = source / relative
                    _check_existing_ancestors(original)
                    with original.open("rb") as stream:
                        while remaining:
                            chunk = stream.read(min(_COPY_CHUNK_BYTES, remaining))
                            if not chunk:
                                raise OSError(f"迁移源文件已更改：{relative}")
                            prefix.update(chunk)
                            remaining -= len(chunk)
                retire_verified_file(staging / relative, None, current, prefix.hexdigest())
        for relative, (staged_file, digest) in copies.files.items():
            if check_path(relative) is None:
                continue
            path = staging / relative
            original = source / relative
            _check_existing_ancestors(original)
            retire_verified_file(path, original, staged_file, digest)
        self._prune_staging(staging, identity, copies)

    def _prune_staging(self, staging: Path, identity: tuple[int, int, int], copies: _StagedCopies) -> None:
        directories = sorted(copies.directories, key=lambda path: -len(path.parts))
        for relative in (*directories, Path(".")):
            self._verify_staging_identity(staging, identity)
            path = staging / relative
            expected = identity if relative == Path(".") else copies.directories[relative]
            try:
                if _directory_identity(path) != expected:
                    raise OSError(f"迁移暂存目录已被替换：{path}")
                reject_named_streams(path)
                path.rmdir()  # The kernel checks emptiness at deletion.
            except FileNotFoundError:
                continue

    @staticmethod
    def _verify_staging_identity(staging: Path, identity: tuple[int, int, int]) -> None:
        if _directory_identity(staging) != identity:
            raise OSError(f"迁移暂存目录已被替换：{staging}")

    def _on_progress(self, copied: int, total: int, message: str) -> None:
        if self._stopped or self.state.phase != "copying":
            return
        self.state = StorageMigrationState(
            phase="copying",
            bytes_copied=int(copied),
            bytes_total=int(total),
            message=message,
            target_root=self.state.target_root,
            migrate_existing=True,
        )
        self.stateChanged.emit()

    def _on_staging_ready(
        self,
        source: Path,
        target: Path,
        inventory: _MigrationInventory,
        staging: Path | None,
        digests: dict[Path, str],
        destinations: _MigrationDestinations | None,
    ) -> None:
        if self._stopped:
            if staging is not None and destinations is not None:
                self._start_cleanup(target, "", staging, destinations, source)
            return
        self.state = StorageMigrationState(
            phase="switching",
            bytes_copied=self.state.bytes_total,
            bytes_total=self.state.bytes_total,
            message="正在释放资源句柄并切换到新路径…",
            target_root=target,
            migrate_existing=True,
        )
        self.stateChanged.emit()
        self._prepare_commit(source, target, True, inventory.packs, staging, inventory, digests, destinations)

    def _prepare_commit(
        self,
        source: Path,
        target: Path,
        migrate_existing: bool,
        packs: list[tuple[str, str, Path]],
        staging: Path | None,
        inventory: _MigrationInventory | None = None,
        digests: dict[Path, str] | None = None,
        destinations: _MigrationDestinations | None = None,
    ) -> None:
        def finish(error: Exception | None = None) -> None:
            self._finalize_commit(source, target, migrate_existing, packs, staging, preparation_error=error,
                                  inventory=inventory, digests=digests, destinations=destinations)

        def verify_destinations() -> None:
            if destinations is None or staging is None:
                return
            self._verify_staging_identity(staging, destinations.staging_identity)
            for relative, proof in destinations.predecessors.items():
                self._check_cancelled()
                verify_predecessor(target / relative, proof, successor=staging / relative)

        try:
            changes = self._prepare_callback(source, target) if self._prepare_callback is not None else ()
            if destinations is not None or any(
                not barrier.is_set() for change in changes for barrier in change.release_barriers
            ):
                worker = threading.Thread(
                    target=self._wait_for_readers, args=(changes, verify_destinations, finish),
                    name="DesktopCompanionStorageDrain", daemon=True,
                )
                worker.start()
                return
            for change in changes:
                change.wait_for_release(self._cancel_drain)
        except Exception as error:
            finish(error)
        else:
            finish()

    def _wait_for_readers(
        self, changes: tuple[PackFileChange, ...], verify: Callable[[], None],
        finish: Callable[[Exception | None], None],
    ) -> None:
        error = None
        try:
            for change in changes:
                change.wait_for_release(self._cancel_drain)
            verify()
        except Exception as exc:
            error = exc
        self._readersReady.emit(finish, error)

    def _on_readers_ready(self, finish: Callable[[Exception | None], None], error: Exception | None) -> None:
        finish(error)

    def _finalize_commit(
        self,
        source: Path,
        target: Path,
        migrate_existing: bool,
        packs: list[tuple[str, str, Path]],
        staging: Path | None,
        *,
        preparation_error: Exception | None = None,
        inventory: _MigrationInventory | None = None,
        digests: dict[Path, str] | None = None,
        destinations: _MigrationDestinations | None = None,
    ) -> None:
        moved_pairs: list[_MigrationMove] = []
        wallpaper_rel_paths: list[Path] = []

        def swap(relative: Path) -> None:
            assert staging is not None and destinations is not None
            self._verify_staging_identity(staging, destinations.staging_identity)
            src_staged, dst_final = staging / relative, target / relative
            proof = destinations.predecessors[relative]
            verify_predecessor_identity(dst_final, proof)
            dst_final.parent.mkdir(parents=True, exist_ok=True)
            staged_identity = _migration_candidate_identity(src_staged)
            backup = None
            if proof is not None:
                # Root setters may clean up completed installer backups during rebinding.
                backup = staging / ".destination-backups" / relative
                _check_existing_ancestors(backup)
                destinations.copies.mkdir(staging, backup.parent.relative_to(staging))
            # Record intent first. Either rename can fail after moving the entry.
            moved_pairs.append(_MigrationMove(dst_final, src_staged, backup, proof, staged_identity))
            if backup is not None:
                dst_final.rename(backup)
                verify_predecessor_identity(backup, proof)
            verify_predecessor_identity(dst_final, None)
            src_staged.rename(dst_final)
            if _migration_candidate_identity(dst_final) != staged_identity:
                raise OSError(f"迁移资源已被替换：{dst_final}")

        try:
            if preparation_error is not None:
                raise preparation_error
            if self._stopped:
                raise RuntimeError("应用正在退出，已中止迁移。")
            target.mkdir(parents=True, exist_ok=True)
            for sub in STORAGE_SUBDIRS:
                directory = target / sub
                if _has_reparse_ancestor(directory):
                    raise ValueError(f"目标资源目录不能包含符号链接或目录联接：{directory}")
                directory.mkdir(parents=True, exist_ok=True)

            with _PACK_INSTALL_LOCK:
                _ensure_no_unresolved_installs(target)
                if migrate_existing:
                    _ensure_no_unresolved_installs(source)
                if staging is not None:
                    if destinations is None:
                        destinations = self._preserve_destinations(target, staging, packs)
                    for sub, pack_key, _ in packs:
                        swap(Path(sub) / pack_key)
                    for relative in destinations.predecessors:
                        if relative.parts[0] == _WALLPAPER_SUBDIR:
                            swap(relative)
                            wallpaper_rel_paths.append(relative)

            # Rebind and save on the GUI thread after readers release the old paths.
            self._commit_callback(source, target, migrate_existing, packs, staging)

        except Exception as exc:
            self._logger.exception("Pack storage switch failed; rolling back")
            rollback_failed = False
            rejected_root = None

            def quarantine_directory() -> Path:
                nonlocal rejected_root
                if rejected_root is None:
                    directory = target / f".migrate-rejected-{uuid4().hex}"
                    _check_existing_ancestors(directory)
                    directory.mkdir()
                    rejected_root = directory
                return rejected_root

            def quarantine(move: _MigrationMove) -> None:
                # The candidate was visible at the final path. It may contain files
                # added after the swap, so keep it outside the staging cleanup tree.
                rejected = quarantine_directory() / move.destination.relative_to(target)
                verify_predecessor_identity(rejected, None)
                rejected.parent.mkdir(parents=True, exist_ok=True)
                move.destination.rename(rejected)
                if _migration_candidate_identity(rejected) != move.staged_identity:
                    raise OSError(f"待退回资源的身份已变化，保留原件：{rejected}")

            with _PACK_INSTALL_LOCK:
                for move in reversed(moved_pairs):
                    try:
                        assert staging is not None and destinations is not None
                        self._verify_staging_identity(staging, destinations.staging_identity)
                        self._restore_destination(move, quarantine)
                    except (OSError, ValueError):
                        rollback_failed = True
                        self._logger.exception("Could not restore %s from %s", move.destination, move.backup)
            if self._rollback_callback is not None:
                try:
                    self._rollback_callback()
                except Exception:
                    rollback_failed = True
                    self._logger.exception("Could not restore application storage bindings")
            if staging is not None and destinations is not None and not rollback_failed:
                if inventory is not None:
                    self._start_cleanup(target, "", staging, destinations, source)
                else:
                    # The caller supplied this staging tree without copy receipts.
                    # Isolate it intact, including any content added during rollback.
                    try:
                        self._verify_staging_identity(staging, destinations.staging_identity)
                        retained = quarantine_directory() / "staging"
                        verify_predecessor_identity(retained, None)
                        staging.rename(retained)
                    except OSError:
                        self._logger.exception("Kept migration staging directory %s", staging)
            if self._stopped:
                return
            err_msg = (
                f"切换存储路径失败，部分目标目录未能回滚：{exc}" if rollback_failed
                else f"切换存储路径失败，已自动回滚：{exc}"
            )
            if rejected_root is not None:
                err_msg += f"换入的内容已保留至「{rejected_root}」。"
            if rollback_failed and staging is not None:
                err_msg += f"迁移暂存内容已保留至「{staging}」。"
            self.state = StorageMigrationState(phase="error", message=err_msg)
            self.stateChanged.emit()
            self.migrationCompleted.emit(False, err_msg)
            return

        migrated = []
        if packs:
            migrated.append(f"{len(packs)} 个资源包")
        if wallpaper_rel_paths:
            migrated.append("壁纸缓存")
        done_msg = f"已切换存储路径并迁移{'和'.join(migrated)}。" if migrated else "已切换灵宠资源存储路径。"
        if staging is not None and destinations is not None:
            if any(proof is not None and proof["backup"] is not None
                   for proof in destinations.predecessors.values()):
                done_msg += f"冲突原件已保全至「{target / _PRESERVED_SUBDIR}」。"
            self.state = StorageMigrationState(
                phase="cleaning", message="正在后台清理旧资源目录…", target_root=target,
                migrate_existing=migrate_existing,
            )
            self.stateChanged.emit()
            self._start_cleanup(
                target, done_msg, staging, destinations, source, inventory, digests, committed=True,
            )
        else:
            self._on_cleanup_finished(target, done_msg, 0)

    @staticmethod
    def _restore_destination(move: _MigrationMove, quarantine: Callable[[_MigrationMove], None]) -> None:
        for path in (move.destination, move.staged, move.backup):
            if path is not None:
                _check_existing_ancestors(path)
        if move.backup is not None:
            if not move.backup.exists():
                # The first rename may have failed before moving the predecessor.
                verify_predecessor_identity(move.destination, move.predecessor)
                return
            verify_predecessor_identity(move.backup, move.predecessor)
        if not move.staged.exists():
            if _migration_candidate_identity(move.destination) != move.staged_identity:
                raise OSError(f"迁移结果身份已变化，保留原件：{move.destination}")
            quarantine(move)
        verify_predecessor_identity(move.destination, None)
        if move.backup is not None:
            verify_predecessor_identity(move.backup, move.predecessor)
            move.backup.rename(move.destination)
            verify_predecessor_identity(move.destination, move.predecessor)

    def _retire_destinations(self, target: Path, staging: Path, plan: _MigrationDestinations) -> None:
        backup_root = staging / ".destination-backups"
        for relative, proof in plan.predecessors.items():
            self._verify_staging_identity(staging, plan.staging_identity)
            previous = backup_root / relative
            entries = verify_predecessor(previous, proof, successor=target / relative)
            if proof is not None:
                retire_predecessor(previous, proof, successor=target / relative, entries=entries)
        self._prune_staging(staging, plan.staging_identity, plan.copies)

    def _start_cleanup(
        self, target: Path, message: str, staging: Path, destinations: _MigrationDestinations,
        source: Path | None = None,
        inventory: _MigrationInventory | None = None, digests: dict[Path, str] | None = None,
        *, committed: bool = False,
    ) -> None:
        def cleanup() -> None:
            warnings = 0
            status_message = message
            try:
                self._verify_staging_identity(staging, destinations.staging_identity)
                if committed:
                    self._retire_destinations(target, staging, destinations)
                else:
                    assert source is not None
                    self._retire_staged_copies(source, staging, destinations.staging_identity, destinations.copies)
            except (OSError, ValueError):
                warnings += 1
                self._logger.exception("Kept migration staging directory %s", staging)
                status_message += f"迁移清理未完成，已保留「{staging}」。"
            if committed and source is not None and inventory is not None and digests is not None:
                for relative, original in inventory.files.items():
                    try:
                        _check_existing_ancestors(source)
                        for parent in reversed(relative.parents[:-1]):
                            info = _ordinary_stat(source / parent)
                            if not info.st_ino or (info.st_dev, info.st_ino) != inventory.directories[parent]:
                                raise OSError(f"迁移后的源目录已被替换：{source / parent}")
                        _check_existing_ancestors(target / relative)
                        retire_verified_file(source / relative, target / relative, original, digests[relative])
                    except OSError:
                        warnings += 1
                        self._logger.warning("Kept migrated source %s", source / relative, exc_info=True)
                for relative, identity in sorted(inventory.directories.items(),
                                                 key=lambda item: -len(item[0].parts)):
                    directory = source / relative
                    try:
                        _check_existing_ancestors(directory)
                        info = _ordinary_stat(directory)
                        if info.st_ino and (info.st_dev, info.st_ino) == identity:
                            reject_named_streams(directory)
                            directory.rmdir()  # Only an inventoried, still-empty directory.
                    except FileNotFoundError:
                        pass
                    except OSError:
                        warnings += 1
            if message and not self._stopped:
                self._cleanupFinished.emit(target, status_message, warnings)

        worker = threading.Thread(target=cleanup, name="DesktopCompanionStorageCleanup", daemon=True)
        try:
            worker.start()
        except RuntimeError:
            self._logger.exception("Could not start storage cleanup for %s", staging)
            if message:
                self._on_cleanup_finished(target, message, 1)

    def _on_cleanup_finished(self, target: Path, message: str, warnings: int) -> None:
        if self._stopped:
            return
        if warnings:
            message += f"（有 {warnings} 项旧资源已保留，请检查原目录）"
        self.state = StorageMigrationState(phase="done", message=message, target_root=target)
        self.stateChanged.emit()
        self.migrationCompleted.emit(True, message)

    def _on_worker_failed(self, error: str) -> None:
        if self._stopped:
            return
        msg = f"迁移资源包失败，已保持原路径不变：{error}"
        self.state = StorageMigrationState(phase="error", message=msg)
        self.stateChanged.emit()
        self.migrationCompleted.emit(False, msg)
