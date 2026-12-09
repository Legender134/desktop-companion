"""Custom pet pack storage resolution, disk accounting, and safe live migration."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import shutil
import stat
import threading
import time
from uuid import uuid4

from PySide6.QtCore import QObject, Qt, Signal

from ._pet_pack_files import _MANIFEST_NAME, is_valid_pet_id
from .hd_pack_service import PackFileAccess, _PACK_INSTALL_LOCK


from .addon_pack import ADDON_MANIFEST_NAME, is_valid_addon_id
from .music_pack import BUILTIN_MUSIC_CATALOG_NAME

_LOGGER = logging.getLogger(__name__)
STORAGE_SUBDIRS = ("pets", "hd-packs", "uhd-packs", "addon-packs", "music-packs")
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


@dataclass(frozen=True, slots=True)
class StorageUsage:
    """Disk usage summary across all managed pack subdirectories."""

    total_bytes: int = 0
    standard_bytes: int = 0
    hd_bytes: int = 0
    uhd_bytes: int = 0
    pack_count: int = 0
    addon_bytes: int = 0
    music_bytes: int = 0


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


def _walk_dir_bytes(entry: Path) -> int:
    total = 0
    for root_str, dirs, files in os.walk(entry, followlinks=False):
        root_path = Path(root_str)
        dirs[:] = [d for d in dirs if not _is_reparse_point(root_path / d)]
        for filename in files:
            fp = root_path / filename
            try:
                info = fp.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _subdir_size_and_packs(subdir: Path, *, mode: str = "pet") -> tuple[int, int]:
    if not subdir.is_dir() or _is_reparse_point(subdir):
        return 0, 0
    total = 0
    packs = 0
    try:
        entries = list(subdir.iterdir())
    except OSError:
        return 0, 0
    for entry in entries:
        if entry.name.startswith(".") or _is_reparse_point(entry) or not entry.is_dir():
            continue
        if mode == "pet":
            if is_valid_pet_id(entry.name) and (entry / _MANIFEST_NAME).is_file():
                packs += 1
            total += _walk_dir_bytes(entry)
        elif mode == "music":
            if is_valid_addon_id(entry.name) and (entry / BUILTIN_MUSIC_CATALOG_NAME).is_file():
                packs += 1
            total += _walk_dir_bytes(entry)
        elif mode == "addon":
            if not is_valid_pet_id(entry.name):
                continue
            try:
                sub_entries = list(entry.iterdir())
            except OSError:
                continue
            for addon_entry in sub_entries:
                if addon_entry.name.startswith(".") or _is_reparse_point(addon_entry) or not addon_entry.is_dir():
                    continue
                if is_valid_addon_id(addon_entry.name) and (addon_entry / ADDON_MANIFEST_NAME).is_file():
                    packs += 1
                total += _walk_dir_bytes(addon_entry)
    return total, packs


def measure_storage_usage(root: Path) -> StorageUsage:
    """Measure exact disk footprint across pets/, hd-packs/, uhd-packs/, addon-packs/, and music-packs/."""
    std_bytes, std_packs = _subdir_size_and_packs(root / "pets", mode="pet")
    hd_bytes, hd_packs = _subdir_size_and_packs(root / "hd-packs", mode="pet")
    uhd_bytes, uhd_packs = _subdir_size_and_packs(root / "uhd-packs", mode="pet")
    addon_bytes, addon_packs = _subdir_size_and_packs(root / "addon-packs", mode="addon")
    music_bytes, music_packs = _subdir_size_and_packs(root / "music-packs", mode="music")
    return StorageUsage(
        total_bytes=std_bytes + hd_bytes + uhd_bytes + addon_bytes + music_bytes,
        standard_bytes=std_bytes,
        hd_bytes=hd_bytes,
        uhd_bytes=uhd_bytes,
        pack_count=std_packs + hd_packs + uhd_packs + addon_packs + music_packs,
        addon_bytes=addon_bytes,
        music_bytes=music_bytes,
    )


def _discover_pack_dirs(root: Path) -> list[tuple[str, str, Path]]:
    """Return [(subdir_name, pack_rel_key, pack_path), ...] for valid installed packs."""
    items: list[tuple[str, str, Path]] = []
    for sub in STORAGE_SUBDIRS:
        sub_path = root / sub
        if not sub_path.is_dir() or _is_reparse_point(sub_path):
            continue
        try:
            children = sorted(sub_path.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in children:
            if child.name.startswith(".") or _is_reparse_point(child) or not child.is_dir():
                continue
            if sub == "addon-packs":
                if not is_valid_pet_id(child.name):
                    continue
                try:
                    addons = sorted(child.iterdir(), key=lambda p: p.name.lower())
                except OSError:
                    continue
                for addon_dir in addons:
                    if addon_dir.name.startswith(".") or _is_reparse_point(addon_dir) or not addon_dir.is_dir():
                        continue
                    if not is_valid_addon_id(addon_dir.name):
                        continue
                    manifest = addon_dir / ADDON_MANIFEST_NAME
                    if not _is_reparse_point(manifest) and manifest.is_file():
                        items.append((sub, f"{child.name}/{addon_dir.name}", addon_dir))
            elif sub == "music-packs":
                if not is_valid_addon_id(child.name):
                    continue
                manifest = child / BUILTIN_MUSIC_CATALOG_NAME
                if not _is_reparse_point(manifest) and manifest.is_file():
                    items.append((sub, child.name, child))
            else:
                if not is_valid_pet_id(child.name):
                    continue
                manifest = child / _MANIFEST_NAME
                if not _is_reparse_point(manifest) and manifest.is_file():
                    items.append((sub, child.name, child))
    return items


def _collect_pack_files(pack_dir: Path) -> list[tuple[Path, Path, int]]:
    """Collect [(source_file, relative_path, size_bytes)] inside one pack directory."""
    files: list[tuple[Path, Path, int]] = []
    for root_str, dirs, filenames in os.walk(pack_dir, followlinks=False):
        cur = Path(root_str)
        dirs[:] = sorted(d for d in dirs if not _is_reparse_point(cur / d))
        for name in sorted(filenames):
            fp = cur / name
            info = fp.lstat()
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            ):
                raise ValueError(f"资源包包含不受支持的符号链接：{fp}")
            if stat.S_ISREG(info.st_mode):
                files.append((fp, fp.relative_to(pack_dir), info.st_size))
    return files


class StorageMigrationController(QObject):
    """Non-blocking background copier + rollback-safe commit coordinator for pack storage."""

    stateChanged = Signal()
    migrationCompleted = Signal(bool, str)

    _progressUpdated = Signal(object, object, str)
    _stagingReady = Signal(object, object, object, object)
    _workerFailed = Signal(str)
    _cleanupFinished = Signal(object, str, int)

    def __init__(
        self,
        *,
        commit_callback: Callable[[Path, Path, bool, list[tuple[str, str, Path]], Path | None], None],
        file_access: PackFileAccess | None = None,
        downloads_active: Callable[[], bool] = lambda: False,
        logger: logging.Logger | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._commit_callback = commit_callback
        self.file_access = file_access
        self._downloads_active = downloads_active
        self._logger = logger or _LOGGER
        self.state = StorageMigrationState()
        self._stopped = False

        self._progressUpdated.connect(self._on_progress, Qt.ConnectionType.QueuedConnection)
        self._stagingReady.connect(self._on_staging_ready, Qt.ConnectionType.QueuedConnection)
        self._workerFailed.connect(self._on_worker_failed, Qt.ConnectionType.QueuedConnection)
        self._cleanupFinished.connect(self._on_cleanup_finished, Qt.ConnectionType.QueuedConnection)

    @property
    def is_busy(self) -> bool:
        return self.state.phase in {"copying", "switching", "cleaning"}

    def stop(self) -> None:
        self._stopped = True

    def start_switch(
        self,
        source_root: Path,
        target_root: Path,
        *,
        migrate_existing: bool,
    ) -> bool:
        if self._stopped or self.is_busy or self._downloads_active():
            return False
        source = Path(source_root).resolve()
        target = Path(target_root).resolve()
        if not migrate_existing:
            self.state = StorageMigrationState(
                phase="switching",
                message="正在切换存储路径…",
                target_root=target,
                migrate_existing=False,
            )
            self.stateChanged.emit()
            self._finalize_commit(source, target, False, [], None)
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
        try:
            packs = _discover_pack_dirs(source)
            if not packs:
                if not self._stopped:
                    self._stagingReady.emit(source, target, [], None)
                return

            plan: list[tuple[str, str, Path, list[tuple[Path, Path, int]]]] = []
            total_bytes = 0
            for sub, pet_id, pack_path in packs:
                files = _collect_pack_files(pack_path)
                plan.append((sub, pet_id, pack_path, files))
                total_bytes += sum(size for _, _, size in files)

            target.mkdir(parents=True, exist_ok=True)
            staging = target / f".migrate-staging-{uuid4().hex[:8]}"
            staging.mkdir(parents=False, exist_ok=False)

            copied = 0
            last_emit = 0.0
            for sub, pet_id, _, files in plan:
                dest_pack = staging / sub / pet_id
                dest_pack.mkdir(parents=True, exist_ok=True)
                for src_file, rel_path, expected_size in files:
                    if self._stopped:
                        raise RuntimeError("应用正在退出，已中止迁移。")
                    dst_file = dest_pack / rel_path
                    dst_file.parent.mkdir(parents=True, exist_ok=True)
                    written = 0
                    with src_file.open("rb") as fin, dst_file.open("wb") as fout:
                        while chunk := fin.read(_COPY_CHUNK_BYTES):
                            fout.write(chunk)
                            written += len(chunk)
                            copied += len(chunk)
                            now = time.monotonic()
                            if not self._stopped and now - last_emit >= 0.08:
                                last_emit = now
                                self._progressUpdated.emit(
                                    copied,
                                    total_bytes,
                                    f"正在迁移资源包：{format_storage_size(copied)} / {format_storage_size(total_bytes)}",
                                )
                    if written != expected_size:
                        raise OSError(f"迁移校验失败，文件长度不一致：{rel_path}")

            if self._stopped:
                shutil.rmtree(staging, ignore_errors=True)
            else:
                self._progressUpdated.emit(
                    total_bytes,
                    total_bytes,
                    f"复制完成（{format_storage_size(total_bytes)}），正在安全切换目录…",
                )
                self._stagingReady.emit(source, target, packs, staging)
        except Exception as exc:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
            if not self._stopped:
                self._workerFailed.emit(str(exc) or "迁移资源包失败。")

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
        packs: list[tuple[str, str, Path]],
        staging: Path | None,
    ) -> None:
        if self._stopped:
            if staging is not None:
                self._start_cleanup(target, "", [staging])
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
        self._finalize_commit(source, target, True, packs, staging)

    def _finalize_commit(
        self,
        source: Path,
        target: Path,
        migrate_existing: bool,
        packs: list[tuple[str, str, Path]],
        staging: Path | None,
    ) -> None:
        moved_pairs: list[tuple[Path, Path, Path | None]] = []
        try:
            target.mkdir(parents=True, exist_ok=True)
            for sub in STORAGE_SUBDIRS:
                (target / sub).mkdir(parents=True, exist_ok=True)

            with _PACK_INSTALL_LOCK:
                if staging is not None:
                    for sub, pack_key, _ in packs:
                        src_staged = staging / sub / pack_key
                        dst_final = target / sub / pack_key
                        dst_final.parent.mkdir(parents=True, exist_ok=True)
                        backup: Path | None = None
                        if dst_final.exists():
                            backup = dst_final.parent / f".previous-{dst_final.name}-{uuid4().hex[:8]}"
                            dst_final.rename(backup)
                        moved_pairs.append((dst_final, src_staged, backup))
                        src_staged.rename(dst_final)

            # Commit callback runs on GUI thread: releases audio/atlas handles,
            # rebinds registry/store/hd controllers, saves settings.ini, and reloads pets.
            self._commit_callback(source, target, migrate_existing, packs, staging)

        except Exception as exc:
            self._logger.exception("Pack storage switch failed; rolling back")
            rollback_failed = False
            with _PACK_INSTALL_LOCK:
                for dst_final, src_staged, backup in reversed(moved_pairs):
                    try:
                        if not src_staged.exists() and dst_final.exists():
                            dst_final.rename(src_staged)
                        if backup is not None:
                            backup.rename(dst_final)
                    except OSError:
                        rollback_failed = True
                        self._logger.exception("Could not restore %s from %s", dst_final, backup)
            if staging is not None:
                self._start_cleanup(target, "", [staging])
            err_msg = (
                f"切换存储路径失败，部分目标目录未能回滚：{exc}" if rollback_failed
                else f"切换存储路径失败，已自动回滚：{exc}"
            )
            self.state = StorageMigrationState(phase="error", message=err_msg)
            self.stateChanged.emit()
            self.migrationCompleted.emit(False, err_msg)
            return

        done_msg = (
            f"已切换存储路径并迁移 {len(packs)} 个资源包。"
            if migrate_existing and packs else "已切换灵宠资源存储路径。"
        )
        obsolete = [backup for _, _, backup in moved_pairs if backup is not None]
        if staging is not None:
            obsolete.append(staging)
        if migrate_existing:
            obsolete.extend(old_pack_dir for _, _, old_pack_dir in packs)
        if obsolete:
            self.state = StorageMigrationState(
                phase="cleaning", message="正在后台清理旧资源目录…", target_root=target,
                migrate_existing=migrate_existing,
            )
            self.stateChanged.emit()
            self._start_cleanup(target, done_msg, obsolete, source if packs else None)
        else:
            self._on_cleanup_finished(target, done_msg, 0)

    def _start_cleanup(
        self, target: Path, message: str, obsolete: list[Path], source: Path | None = None,
    ) -> None:
        def cleanup() -> None:
            warnings = 0
            for directory in obsolete:
                try:
                    shutil.rmtree(directory)
                except FileNotFoundError:
                    pass
                except OSError:
                    warnings += 1
                    self._logger.exception("Could not remove migration directory %s", directory)
            if source is not None:
                for sub in STORAGE_SUBDIRS:
                    try:
                        (source / sub).rmdir()
                    except OSError:
                        pass
            if message and not self._stopped:
                self._cleanupFinished.emit(target, message, warnings)

        worker = threading.Thread(target=cleanup, name="DesktopCompanionStorageCleanup", daemon=True)
        try:
            worker.start()
        except RuntimeError:
            self._logger.exception("Could not start storage cleanup for %s", obsolete)
            if message:
                self._on_cleanup_finished(target, message, len(obsolete))

    def _on_cleanup_finished(self, target: Path, message: str, warnings: int) -> None:
        if self._stopped:
            return
        if warnings:
            message += f"（有 {warnings} 个旧目录未自动删除，可稍后手动清理）"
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
