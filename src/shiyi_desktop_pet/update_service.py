"""Auto-update checking, SHA-256 verified downloading, and installer launch."""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import datetime
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from uuid import uuid4

from PySide6.QtCore import QObject, Qt, QTimer, Signal

from ._delta_apply import APPLY_SCRIPT, INSTALLER_SCRIPT
from ._pack_archive_io import (
    catalog_http_url, download_size, open_http, read_bounded, response_http_url, stream_download,
    throttled_download_progress, validate_http_url,
)
from ._release_signing import verify_release_manifest
from .product import APP_IDENTIFIER, PRODUCT_VERSION, RELEASE_SIGNING_PUBLIC_KEYS, resolve_server_url


_LOGGER = logging.getLogger(__name__)
_VERSION_PART_RE = re.compile(r"\d+")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_WINDOWS_DEVICE_RE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])(?:\.|$)", re.I)
_UNINSTALL_FILE_RE = re.compile(r"unins.*\.(?:exe|dat|msg)", re.I)
_DOWNLOAD_CHUNK_BYTES = 64 * 1024
_MAX_MANIFEST_BYTES = 4 * 1024 * 1024
_MAX_INSTALLER_BYTES = 1024 * 1024 * 1024
_DELTA_PROGRESS_INTERVAL = 0.1
_CAS_OBJECTS_ENDPOINT = "/api/v1/update/objects/{sha256}"
_APP_EXE = "DesktopCompanion.exe"
_INSTALLED_MANIFEST = ".installed-manifest.json"
_UPDATE_SUFFIXES = frozenset({".exe", ".tmp", ".part", ".zip"})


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
    cleaned = (filename or "").strip()
    if (cleaned and _SAFE_NAME_RE.fullmatch(cleaned) and ".." not in cleaned
            and not _WINDOWS_DEVICE_RE.match(cleaned) and cleaned.lower().endswith(".exe")):
        return cleaned
    safe_ver = re.sub(r"[^A-Za-z0-9._-]", "_", (fallback_version or "latest").strip()[:40]) or "latest"
    while ".." in safe_ver:
        safe_ver = safe_ver.replace("..", "_")
    return f"DesktopCompanion-Setup-{safe_ver}.exe"


def _validate_http_url(url: str) -> str:
    return validate_http_url(url, pack_name="更新")


def format_size(num_bytes: int | None) -> str:
    if num_bytes is None or num_bytes <= 0:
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
    delta_available: bool = False
    files_manifest_url: str = ""
    delta_url: str = ""  # Legacy metadata, never used for downloading.
    signature: str = ""
    signature_key_id: str = ""
    files_manifest_sha256: str = ""
    product: str = APP_IDENTIFIER
    format_version: int = 1
    cas_objects_url_template: str = ""
    cas_objects_available: bool | None = None

    @property
    def supports_cas_objects(self) -> bool:
        return bool(self.cas_objects_url_template) and self.cas_objects_available is not False

    @classmethod
    def from_dict(cls, data: dict[str, Any], server_url: str = "") -> ReleaseManifest:
        version = str(data.get("version", "") or "").strip()
        if not version:
            raise ValueError("服务器返回的更新清单缺少版本号。")

        def endpoint(key: str) -> str:
            value = str(data.get(key, "") or "").strip()
            return catalog_http_url(server_url, value, pack_name="更新") if server_url and value else value

        def optional_text(key: str) -> str:
            value = data.get(key)
            return value.strip() if isinstance(value, str) else ""

        product = data.get("product", APP_IDENTIFIER)
        format_version = data.get("format_version", 1)
        if not isinstance(product, str) or type(format_version) is not int:
            raise ValueError("更新清单的产品或签名格式无效。")
        download_url = endpoint("download_url")
        if download_url:
            download_url = _validate_http_url(download_url)
        try:
            size_bytes = max(0, int(data.get("size_bytes", 0) or 0))
        except (TypeError, ValueError):
            size_bytes = 0
        cas_template = endpoint("cas_objects_url_template")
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
            delta_available=data.get("delta_available") is True,
            files_manifest_url=endpoint("files_manifest_url"),
            delta_url=endpoint("delta_url"),
            signature=optional_text("signature"),
            signature_key_id=optional_text("signature_key_id"),
            files_manifest_sha256=optional_text("files_manifest_sha256").lower(),
            product=product,
            format_version=format_version,
            cas_objects_url_template=cas_template,
            cas_objects_available=data.get("cas_objects_available", bool(cas_template)) is True,
        )


@dataclass(frozen=True, slots=True)
class UpdateSnapshot:
    phase: str = "idle"  # idle | checking | up_to_date | available | downloading | ready | installing | error
    current_version: str = PRODUCT_VERSION
    release: ReleaseManifest | None = None
    downloaded_path: Path | None = None
    bytes_downloaded: int = 0
    bytes_total: int | None = None
    message: str = ""
    checked_at: str = ""
    silent_error: bool = False
    update_mode: str = "full"
    delta_download_bytes: int = 0
    delta_changed_count: int = 0
    delta_deleted_count: int = 0


@dataclass(frozen=True, slots=True)
class DeltaUpdatePlan:
    target_version: str
    files_manifest: tuple[dict[str, Any], ...]
    changed_files: tuple[dict[str, Any], ...]
    deleted_paths: tuple[str, ...]
    download_bytes: int
    full_bytes: int
    staging_dir: Path
    install_dir: Path
    local_sources: dict[str, Path]


class DownloadCancelledError(Exception):
    """Raised when the user cancels an active update download."""


def _check_cancelled(event: threading.Event | None) -> None:
    if event is not None and event.is_set():
        raise DownloadCancelledError("已取消下载。")


def _path_info(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"更新路径不能包含链接：{path}")
    return info


def _directory(path: Path, *, create: bool = False) -> Path:
    path = Path(path).absolute()
    if ".." in path.parts:
        raise ValueError("更新目录无效。")
    for parent in (*reversed(path.parents), path):
        info = _path_info(parent)
        if info is None and create:
            parent.mkdir(exist_ok=True)
        elif info is not None and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"更新目录无效：{parent}")
    return path


def _relative_parts(path: object) -> list[str]:
    if not isinstance(path, str) or not path or len(path) > 1024:
        raise ValueError("文件清单路径无效。")
    parts = path.split("/")
    for part in parts:
        if (not part or len(part) > 255 or part.endswith((".", " "))
                or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF or c in '<>:"\\|?*' for c in part)
                or _WINDOWS_DEVICE_RE.match(part)):
            raise ValueError(f"文件清单路径无效：{path}")
    return parts


def _protected_install_root(root: Path) -> bool:
    for name in ("APPDATA", "LOCALAPPDATA"):
        if data_dir := os.environ.get(name):
            data = Path(data_dir).absolute() / "DesktopCompanion"
            if root.is_relative_to(data) or data.is_relative_to(root):
                return True
    return root == Path(root.anchor)


def _validate_remote_files(
    remote_files: list[dict[str, Any]], preserved_names: frozenset[str],
) -> tuple[dict[str, Any], ...]:
    if not isinstance(remote_files, list) or not 1 <= len(remote_files) <= 10000:
        raise ValueError("文件清单格式无效。")
    seen: set[tuple[str, ...]] = set()
    directories: dict[tuple[str, ...], tuple[str, ...]] = {}
    sizes: dict[str, int] = {}
    files = []
    for entry in remote_files:
        if not isinstance(entry, dict):
            raise ValueError("文件清单条目无效。")
        parts = _relative_parts(entry.get("path"))
        key = tuple(part.casefold() for part in parts)
        if key in seen or any(_UNINSTALL_FILE_RE.fullmatch(part) for part in parts) or key[0] in preserved_names:
            raise ValueError(f"文件清单路径重复或受保护：{entry['path']}")
        seen.add(key)
        for index in range(1, len(parts)):
            parent = tuple(parts[:index])
            if directories.setdefault(key[:index], parent) != parent:
                raise ValueError("文件清单目录大小写冲突。")
        digest, size = entry.get("sha256"), entry.get("size")
        if (not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest.lower())
                or type(size) is not int or size < 0):
            raise ValueError("文件清单 SHA-256 或大小无效。")
        digest = digest.lower()
        if sizes.setdefault(digest, size) != size:
            raise ValueError("同一对象的大小不一致。")
        files.append({"path": entry["path"], "sha256": digest, "size": size})
    if seen.intersection(directories):
        raise ValueError("文件清单存在文件与目录路径冲突。")
    return tuple(files)


def _hash_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _read_managed_paths(root: Path) -> set[str]:
    path = root / _INSTALLED_MANIFEST
    info = _path_info(path)
    if info is None:
        return set()
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_MANIFEST_BYTES:
        raise ValueError("本地安装清单无效。")
    with path.open("rb") as handle:
        data = json.loads(read_bounded(handle, _MAX_MANIFEST_BYTES, label="本地安装清单"))
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list) or len(files) > 10000:
        raise ValueError("本地安装清单无效。")
    managed = set()
    for relative in files:
        parts = _relative_parts(relative)
        key = relative.casefold()
        if (key in managed or parts[0].casefold() == _INSTALLED_MANIFEST
                or any(_UNINSTALL_FILE_RE.fullmatch(part) for part in parts)):
            raise ValueError("本地安装清单包含重复或受保护的路径。")
        managed.add(key)
    return managed


def compute_delta_plan(
    install_dir: Path,
    remote_files: list[dict[str, Any]],
    *,
    preserved_names: frozenset[str] = frozenset(),
    target_version: str = "",
    staging_dir: Path | None = None,
) -> DeltaUpdatePlan:
    """Plan deletions only for existing files listed in the prior installation manifest."""
    root = _directory(install_dir)
    if not root.is_dir() or _protected_install_root(root):
        raise ValueError("安装目录无效。")
    managed = _read_managed_paths(root)
    preserved = frozenset(name.casefold() for name in preserved_names) | {_INSTALLED_MANIFEST}
    files = _validate_remote_files(remote_files, preserved)
    by_hash = {entry["sha256"]: entry["size"] for entry in files}
    sizes = set(by_hash.values())
    local_files: dict[str, tuple[str, str]] = {}
    local_dirs: set[str] = set()
    local_sources: dict[str, Path] = {}

    def scan(directory: Path) -> None:
        for path in directory.iterdir():
            if _UNINSTALL_FILE_RE.fullmatch(path.name) or (directory == root and path.name.casefold() in preserved):
                continue
            info = _path_info(path)
            if info is None:
                continue
            relative = path.relative_to(root).as_posix()
            key = relative.casefold()
            if key in local_files or key in local_dirs:
                raise ValueError("安装目录存在大小写冲突。")
            if stat.S_ISDIR(info.st_mode):
                local_dirs.add(key)
                scan(path)
            elif stat.S_ISREG(info.st_mode):
                _relative_parts(relative)
                digest = _hash_file(path) if info.st_size in sizes else ""
                local_files[key] = (relative, digest)
                if digest in by_hash:
                    local_sources.setdefault(digest, path)
            else:
                raise ValueError(f"安装目录包含不支持的文件：{relative}")

    scan(root)
    changed = []
    for entry in files:
        key = entry["path"].casefold()
        parts = key.split("/")
        if key in local_dirs or any("/".join(parts[:i]) in local_files for i in range(1, len(parts))):
            raise ValueError("安装路径类型发生变化，需要使用完整安装程序。")
        if local_files.pop(key, ("", ""))[1] != entry["sha256"]:
            changed.append(entry)

    missing = {entry["sha256"] for entry in changed} - local_sources.keys()
    return DeltaUpdatePlan(
        target_version=target_version,
        files_manifest=files,
        changed_files=tuple(changed),
        deleted_paths=tuple(sorted(
            relative for key, (relative, _) in local_files.items()
            if key in managed and key != _APP_EXE.casefold()
        )),
        download_bytes=sum(by_hash[digest] for digest in missing),
        full_bytes=sum(entry["size"] for entry in files),
        staging_dir=staging_dir if staging_dir is not None else Path(tempfile.gettempdir()) / f"delta-{uuid4().hex}",
        install_dir=root,
        local_sources={entry["sha256"]: local_sources[entry["sha256"]] for entry in changed
                       if entry["sha256"] in local_sources},
    )


def _check_release_signature(
    manifest: Mapping[str, Any], public_keys: Mapping[str, str] | None, require_signature: bool | None,
) -> None:
    keys = RELEASE_SIGNING_PUBLIC_KEYS if public_keys is None else public_keys
    if (keys or require_signature) and not verify_release_manifest(manifest, keys):
        raise ValueError("更新清单的发布签名缺失或无效。")


def fetch_release_files(
    release: ReleaseManifest,
    *,
    timeout: float = 10.0,
    opener: Callable[..., Any] | None = None,
    public_keys: Mapping[str, str] | None = None,
    require_signature: bool | None = None,
) -> list[dict[str, Any]]:
    _check_release_signature(asdict(release), public_keys, require_signature)
    url = _validate_http_url(release.files_manifest_url)
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with (opener or open_http)(request, timeout=timeout) as response:
        body = read_bounded(response, _MAX_MANIFEST_BYTES, label="增量文件清单")
    digest = release.files_manifest_sha256
    if digest and (not _SHA256_RE.fullmatch(digest) or not hmac.compare_digest(hashlib.sha256(body).hexdigest(), digest)):
        raise ValueError("增量文件清单完整性校验失败（SHA-256 不匹配）。")
    data = json.loads(body)
    if not isinstance(data, dict) or data.get("version") != release.version:
        raise ValueError("增量文件清单的版本已变更。")
    return data.get("files", [])


fetch_files_manifest = fetch_release_files


def _copy_verified_object(
    stream: Any, destination: Path, digest: str, size: int, cancel: threading.Event | None,
    on_chunk: Callable[[int], None] | None = None,
) -> None:
    hasher = hashlib.sha256()
    length = 0
    with destination.open("xb") as output:
        while True:
            _check_cancelled(cancel)
            chunk = stream.read(min(_DOWNLOAD_CHUNK_BYTES, size - length + 1))
            _check_cancelled(cancel)
            if not chunk:
                break
            length += len(chunk)
            if length > size:
                raise ValueError("增量文件大小不匹配。")
            hasher.update(chunk)
            output.write(chunk)
            if on_chunk is not None:
                on_chunk(len(chunk))
    if length != size or not hmac.compare_digest(hasher.hexdigest(), digest):
        raise ValueError("增量文件完整性校验失败（SHA-256 或大小不匹配）。")


def download_delta_update(
    release: ReleaseManifest,
    plan: DeltaUpdatePlan,
    *,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
    timeout: float = 30.0,
    opener: Callable[..., Any] | None = None,
) -> Path:
    if plan.target_version != release.version:
        raise ValueError("增量更新计划的版本已变更。")
    template = release.cas_objects_url_template
    if (not release.supports_cas_objects or template.count("{sha256}") != 1
            or not urlsplit(template).path.endswith(_CAS_OBJECTS_ENDPOINT)):
        raise ValueError("增量对象下载地址模板不可用。")
    _check_cancelled(cancel_event)
    parent = _directory(plan.staging_dir.parent, create=True)
    stage = parent / plan.staging_dir.name
    if (not stage.name.startswith("delta-") or stage.is_relative_to(plan.install_dir)
            or plan.install_dir.is_relative_to(stage)):
        raise ValueError("增量暂存目录无效。")
    stage.mkdir()
    try:
        payload = stage / "payload"
        payload.mkdir()
        by_hash: dict[str, list[dict[str, Any]]] = {}
        for entry in plan.changed_files:
            by_hash.setdefault(entry["sha256"], []).append(entry)

        def stage_object(digest: str, stream: Any, on_chunk: Callable[[int], None] | None = None) -> None:
            entries = by_hash[digest]
            first = entries[0]
            target = payload.joinpath(*_relative_parts(first["path"]))
            target.parent.mkdir(parents=True, exist_ok=True)
            _copy_verified_object(stream, target, digest, first["size"], cancel_event, on_chunk)
            for item in entries[1:]:
                _check_cancelled(cancel_event)
                copy = payload.joinpath(*_relative_parts(item["path"]))
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(target, copy)

        for digest, source in plan.local_sources.items():
            _check_cancelled(cancel_event)
            _directory(source.parent)
            if _path_info(source) is None:
                raise FileNotFoundError(source)
            with source.open("rb") as stream:
                stage_object(digest, stream)

        missing = [digest for digest in by_hash if digest not in plan.local_sources]
        downloaded = 0
        last_progress = float("-inf")
        progress_lock = threading.Lock()

        def report_progress(count: int) -> None:
            nonlocal downloaded, last_progress
            with progress_lock:
                downloaded += count
                now = time.monotonic()
                if progress_cb is not None and now - last_progress >= _DELTA_PROGRESS_INTERVAL:
                    last_progress = now
                    progress_cb(downloaded, plan.download_bytes)

        if missing:
            open_fn = opener or open_http
            failed = threading.Event()

            def fetch_object(digest: str) -> None:
                if failed.is_set():
                    return
                try:
                    _check_cancelled(cancel_event)
                    request = urllib.request.Request(
                        _validate_http_url(template.replace("{sha256}", digest)),
                        headers={"Accept": "application/octet-stream"},
                    )
                    try:
                        with open_fn(request, timeout=timeout) as response:
                            stage_object(digest, response, report_progress)
                    except urllib.error.HTTPError as error:
                        error.close()
                        raise
                except BaseException:
                    failed.set()
                    raise

            with ThreadPoolExecutor(max_workers=4) as executor:
                for _ in executor.map(fetch_object, missing):
                    pass

        _check_cancelled(cancel_event)
        report_progress(0)
        _check_cancelled(cancel_event)
        (stage / "apply_plan.json").write_text(json.dumps({
            "version": plan.target_version,
            "install_dir": str(plan.install_dir),
            "changed_files": plan.changed_files,
            "deleted_paths": plan.deleted_paths,
            "managed_paths": [entry["path"] for entry in plan.files_manifest],
            "exe_path": str(plan.install_dir / _APP_EXE),
        }, ensure_ascii=False), encoding="utf-8")
        return stage
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def _launch_powershell_script(source: str, arguments: list[str], *, on_started=None) -> Path:
    if sys.platform != "win32":
        raise RuntimeError("此更新助手仅支持 Windows。")
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    with tempfile.NamedTemporaryFile(mode="w", prefix="DesktopCompanion-update-", suffix=".ps1",
                                     encoding="utf-8-sig", delete=False) as file:
        script = Path(file.name)
        file.write(source)
    try:
        process = subprocess.Popen(
            [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(script), *arguments],
            cwd=str(powershell.parent), close_fds=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            # Windows PowerShell needs its own hidden console to execute -File.
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except BaseException:
        script.unlink(missing_ok=True)
        raise
    if on_started is not None:
        on_started(process)
    return script


def launch_delta_apply_helper(
    plan_dir: Path, *, current_pid: int, relaunch_exe: Path | None = None, wait_timeout_sec: int = 30,
) -> Path:
    stage = _directory(plan_dir)
    if not stage.name.startswith("delta-") or current_pid <= 0 or not 1 <= wait_timeout_sec <= 30:
        raise ValueError("增量更新助手参数无效。")
    plan_path = stage / "apply_plan.json"
    info = _path_info(plan_path)
    if info is None or not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError(plan_path)
    arguments = ["-PlanDir", str(stage), "-CurrentPid", str(current_pid), "-TimeoutSeconds", str(wait_timeout_sec)]
    if relaunch_exe is not None:
        arguments.extend(["-RelaunchExe", str(relaunch_exe.absolute())])
    lease = stage / ".applying"
    lease.touch(exist_ok=False)
    try:
        return _launch_powershell_script(APPLY_SCRIPT, arguments)
    except BaseException:
        lease.unlink(missing_ok=True)
        raise


def cleanup_update_artifacts(
    updates_dir: Path,
    *,
    hd_packs_dir: Path | None = None,
    uhd_packs_dir: Path | None = None,
    user_pets_dir: Path | None = None,
    before_ns: int | None = None,
) -> None:
    """Sweep interrupted updates and pack installs while preserving installed pets."""
    roots = [
        (updates_dir, "updates"),
        (hd_packs_dir, "hd"),
        (uhd_packs_dir, "hd"),
        (user_pets_dir, "user"),
    ]
    locked_installers: dict[Path, os.stat_result] = {}
    for directory, kind in roots:
        if directory is None:
            continue
        try:
            entries = list(_directory(directory).iterdir())
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            _LOGGER.warning("Could not inspect update cache %s: %s", directory, error)
            continue
        for path in entries:
            name = path.name.casefold()
            info = None
            try:
                info = _path_info(path)
                if info is None:
                    continue
                # A background sweep must leave new downloads and staging trees alone.
                if before_ns is not None and max(info.st_ctime_ns, info.st_mtime_ns) >= before_ns:
                    continue
                if kind != "updates":
                    is_temp_dir = name == ".tmp" or ".staging-" in name
                    if kind == "hd":
                        is_temp_dir |= path.suffix.casefold() == ".tmp" or ".staging" in name
                    if (stat.S_ISDIR(info.st_mode) and is_temp_dir
                            and (kind == "user" or not (path / "pet.json").exists())):
                        if name == ".tmp":
                            # Downloads create staging children under this same lock.
                            # Detach only the unchanged tree, then delete off-lock.
                            from .hd_pack_service import _PACK_INSTALL_LOCK

                            with _PACK_INSTALL_LOCK:
                                current = _path_info(path)
                                if (current is None or not stat.S_ISDIR(current.st_mode)
                                        or not os.path.samestat(info, current)
                                        or current.st_mtime_ns != info.st_mtime_ns
                                        or current.st_ctime_ns != info.st_ctime_ns
                                        or (kind == "hd" and (path / "pet.json").exists())):
                                    continue
                                path = path.rename(path.with_name(f".staging-{uuid4().hex}"))
                        shutil.rmtree(path)
                    elif kind == "hd" and stat.S_ISREG(info.st_mode) and path.suffix.casefold() == ".tmp":
                        path.unlink()
                elif stat.S_ISREG(info.st_mode) and path.suffix.casefold() in _UPDATE_SUFFIXES:
                    path.unlink()
                elif stat.S_ISDIR(info.st_mode) and name.startswith("delta-"):
                    if (path / ".recovery").exists() or _active_apply_lease(path / ".applying"):
                        continue
                    shutil.rmtree(path)
            except PermissionError as error:
                if kind == "updates" and info is not None and stat.S_ISREG(info.st_mode) and path.suffix.lower() == ".exe":
                    locked_installers[path] = info
                else:
                    _LOGGER.warning("Could not clean update artifact %s: %s", path, error)
            except (OSError, ValueError) as error:
                _LOGGER.warning("Could not clean update artifact %s: %s", path, error)
    if locked_installers:
        try:
            threading.Thread(target=_retry_installer_cleanup, args=(locked_installers,),
                             name="DesktopCompanionUpdateCleanup", daemon=True).start()
        except RuntimeError:
            _LOGGER.exception("Could not schedule installer cleanup")


def _retry_installer_cleanup(installers: dict[Path, os.stat_result]) -> None:
    # An older setup may start the app before Windows releases the setup executable.
    for _ in range(120):
        time.sleep(1)
        for path, original in tuple(installers.items()):
            try:
                _directory(path.parent)
                info = _path_info(path)
                if (info is not None and os.path.samestat(info, original)
                        and (info.st_size, info.st_mtime_ns) == (original.st_size, original.st_mtime_ns)):
                    path.unlink()
            except PermissionError:
                continue
            except (OSError, ValueError) as error:
                _LOGGER.warning("Could not clean update artifact %s: %s", path, error)
            del installers[path]
        if not installers:
            return
    for path in installers:
        _LOGGER.warning("Installer still locked after update cache cleanup: %s", path)


def _active_apply_lease(path: Path) -> bool:
    info = _path_info(path)
    if info is None:
        return False
    if time.time() - info.st_mtime < 60:
        return True  # The detached helper may still be starting.
    try:
        with path.open("rb"):
            return False
    except PermissionError:
        return True  # The helper holds the file with FileShare.None.


def fetch_latest_release(
    server_url: str,
    *,
    timeout: float = 10.0,
    opener: Callable[..., Any] | None = None,
    public_keys: Mapping[str, str] | None = None,
    require_signature: bool | None = None,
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
    open_fn = opener or open_http
    try:
        with open_fn(request, timeout=timeout) as response:
            source = response_http_url(response, url)
            raw = read_bounded(response, 256 * 1024, label="更新清单")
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
    _check_release_signature(data, public_keys, require_signature)
    return ReleaseManifest.from_dict(data, server_url=source)


fetch_latest_manifest = fetch_latest_release


def download_and_verify_installer(
    release: ReleaseManifest,
    target_dir: Path,
    *,
    progress_cb: Callable[[int, int | None], None] | None = None,
    cancel_event: threading.Event | None = None,
    timeout: float = 30.0,
    opener: Callable[..., Any] | None = None,
) -> Path:
    url = _validate_http_url(release.download_url)
    if release.size_bytes > _MAX_INSTALLER_BYTES:
        raise ValueError("安装包超过下载大小上限。")
    if not _SHA256_RE.fullmatch(release.sha256.lower()):
        raise ValueError("安装包缺少有效的 SHA-256，无法验证下载。")
    if release.filename:
        parts = _relative_parts(release.filename)
        if len(parts) != 1:
            raise ValueError("安装包文件名无效。")
    target_dir = _directory(target_dir, create=True)
    filename = safe_installer_filename(release.filename, release.version)
    final_path = target_dir / filename
    _path_info(final_path)
    part_path = target_dir / f"{uuid4().hex}.part"

    request = urllib.request.Request(
        url,
        headers={"User-Agent": f"DesktopCompanion/{PRODUCT_VERSION}"},
        method="GET",
    )
    open_fn = opener or open_http
    part_created = False
    report_progress = throttled_download_progress(progress_cb)
    try:
        _check_cancelled(cancel_event)
        with open_fn(request, timeout=timeout) as response:
            with part_path.open("xb") as output:
                part_created = True
                downloaded, digest = stream_download(
                    response, output, max_bytes=_MAX_INSTALLER_BYTES, expected_size=release.size_bytes,
                    progress_cb=report_progress, check_cancelled=lambda: _check_cancelled(cancel_event),
                    disk_path=target_dir, label="安装包",
                )
        _check_cancelled(cancel_event)
        if downloaded <= 0:
            raise RuntimeError("下载的安装包为空。")
        report_progress(downloaded, downloaded)
        _check_cancelled(cancel_event)
        if not hmac.compare_digest(digest, release.sha256.lower()):
            raise ValueError("安装包完整性校验失败（SHA-256 不匹配），已自动清理。")
        part_path.replace(final_path)
        return final_path
    except BaseException:
        if part_created:
            part_path.unlink(missing_ok=True)
        raise


def _installer_size(path: Path) -> int:
    info = _path_info(path)
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
        raise OSError("安装包不存在或为空。")
    return info.st_size


def launch_installer(installer_path: Path, *, sha256: str, on_started=None) -> Path:
    path = _directory(installer_path.parent) / installer_path.name
    info = _path_info(path)
    if info is None or not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError("找不到已下载的安装包文件。")
    if path.suffix.lower() != ".exe" or not _SHA256_RE.fullmatch(sha256.lower()):
        raise ValueError("安装包文件名或 SHA-256 无效。")
    return _launch_powershell_script(
        INSTALLER_SCRIPT, ["-Installer", str(path), "-Sha256", sha256], on_started=on_started,
    )


class UpdateController(QObject):
    """Non-blocking Qt controller for update checks, downloads, and installer launch."""

    stateChanged = Signal()
    updateAvailable = Signal(object)
    deltaApplyStarted = Signal()

    _checkFinished = Signal(bool, object, object, str, bool)  # ok, manifest, plan, error, silent
    _downloadProgress = Signal(object, object)  # downloaded, total (may exceed a C int)
    _downloadFallback = Signal(object)
    _downloadFinished = Signal(bool, object, str, bool)  # ok, path, error, cancelled

    def __init__(
        self,
        *,
        server_url: str | None = None,
        current_version: str = PRODUCT_VERSION,
        updates_dir: Path | None = None,
        install_dir: Path | None = None,
        manifest_fetcher: Callable[[str], ReleaseManifest] | None = None,
        public_keys: Mapping[str, str] | None = None,
        require_signature: bool | None = None,
        downloader: Callable[..., Path] | None = None,
        installer_launcher: Callable[[Path], subprocess.Popen | None] | None = None,
        logger: logging.Logger | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.server_url = resolve_server_url(server_url)
        self.current_version = current_version
        local_root = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "DesktopCompanion"
        self.updates_dir = Path(updates_dir) if updates_dir is not None else local_root / "updates"
        self.install_dir = Path(install_dir) if install_dir is not None else (
            Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else None
        )
        self._fetch_manifest = manifest_fetcher
        self._public_keys = dict(RELEASE_SIGNING_PUBLIC_KEYS if public_keys is None else public_keys)
        self._require_signature = require_signature
        self._download_installer = downloader or download_and_verify_installer
        self._launch_installer = installer_launcher
        self._logger = logger or _LOGGER
        self._snapshot = UpdateSnapshot(current_version=current_version)
        self._checking = False
        self._downloading = False
        self._applying = False
        self._installer_process = None
        self._delta_plan: DeltaUpdatePlan | None = None
        self._stopped = False
        self._cancel_event = threading.Event()
        self._notified_versions: set[str] = set()

        self._checkFinished.connect(self._on_check_finished, Qt.ConnectionType.QueuedConnection)
        self._downloadProgress.connect(self._on_download_progress, Qt.ConnectionType.QueuedConnection)
        self._downloadFallback.connect(self._on_download_fallback, Qt.ConnectionType.QueuedConnection)
        self._downloadFinished.connect(self._on_download_finished, Qt.ConnectionType.QueuedConnection)

    @property
    def snapshot(self) -> UpdateSnapshot:
        return self._snapshot

    @property
    def has_update(self) -> bool:
        snap = self._snapshot
        return (snap.phase in {"available", "downloading", "ready", "installing", "error"}
                and snap.release is not None and is_newer_version(snap.release.version, snap.current_version))

    def _set_snapshot(self, snapshot: UpdateSnapshot) -> None:
        self._snapshot = snapshot
        self.stateChanged.emit()

    def check_for_updates(self, *, silent: bool = False) -> bool:
        if (self._stopped or self._checking or self._downloading or self._applying
                or (self._snapshot.phase == "ready" and self._snapshot.update_mode == "delta")):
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
        try:
            worker.start()
        except RuntimeError as error:
            self._on_check_finished(False, None, None, str(error), silent)
            return False
        return True

    def _fetch_verified_manifest(self) -> ReleaseManifest:
        if self._fetch_manifest is None:
            return fetch_latest_release(
                self.server_url, public_keys=self._public_keys, require_signature=self._require_signature,
            )
        manifest = self._fetch_manifest(self.server_url)
        _check_release_signature(asdict(manifest), self._public_keys, self._require_signature)
        return manifest

    def _run_check(self, silent: bool) -> None:
        try:
            manifest = self._fetch_verified_manifest()
        except Exception as error:
            if not self._stopped:
                self._checkFinished.emit(False, None, None, str(error), silent)
            return
        plan = None
        newer = is_newer_version(manifest.version, self.current_version)
        cached = self._existing_verified_installer(manifest) if newer else None
        if newer and cached is None and self.install_dir is not None and manifest.supports_cas_objects:
            try:
                install_dir = _directory(self.install_dir)
                if _protected_install_root(install_dir):
                    raise ValueError("安装目录无效。")
                with tempfile.TemporaryFile(dir=install_dir):
                    pass  # os.access on Windows does not check directory ACLs.
                candidate = compute_delta_plan(
                    install_dir, fetch_release_files(
                        manifest, public_keys=self._public_keys, require_signature=self._require_signature,
                    ), target_version=manifest.version,
                    staging_dir=self.updates_dir / f"delta-{uuid4().hex}",
                )
                if not any(entry["path"].casefold() == _APP_EXE.casefold() for entry in candidate.files_manifest):
                    raise ValueError("增量文件清单缺少程序入口。")
                if (not manifest.download_url or not manifest.size_bytes
                        or candidate.download_bytes * 100 < manifest.size_bytes * 85):
                    plan = candidate
            except Exception as error:
                self._logger.info("Delta update planning failed, using installer: %s", error)
        if not self._stopped:
            self._checkFinished.emit(True, manifest, cached or plan, "", silent)

    def _on_check_finished(self, ok: bool, manifest: object, plan: object, error: str, silent: bool) -> None:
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
            cached = plan if isinstance(plan, Path) else None
            cached_size = 0
            if cached is not None:
                try:
                    cached_size = _installer_size(cached)
                except (OSError, ValueError):
                    cached = None
            self._delta_plan = plan if isinstance(plan, DeltaUpdatePlan) else None
            delta = self._delta_plan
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
                    bytes_downloaded=cached_size,
                    bytes_total=delta.download_bytes if delta else download_size(manifest.size_bytes),
                    message=message,
                    checked_at=checked_at,
                    update_mode="delta" if delta else "full",
                    delta_download_bytes=delta.download_bytes if delta else 0,
                    delta_changed_count=len(delta.changed_files) if delta else 0,
                    delta_deleted_count=len(delta.deleted_paths) if delta else 0,
                )
            )
            if manifest.version not in self._notified_versions:
                self._notified_versions.add(manifest.version)
                self.updateAvailable.emit(manifest)
            return

        self._delta_plan = None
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
        if not _SHA256_RE.fullmatch(manifest.sha256.lower()):
            return None
        try:
            _directory(candidate.parent)
            info = _path_info(candidate)
            if info is not None and stat.S_ISREG(info.st_mode) and hmac.compare_digest(
                _hash_file(candidate), manifest.sha256.lower(),
            ):
                return candidate
        except (OSError, ValueError):
            return None
        return None

    def download_update(self) -> bool:
        release = self._snapshot.release
        plan = self._delta_plan if self._snapshot.update_mode == "delta" else None
        if self._stopped or self._checking or self._downloading or self._applying or release is None:
            return False
        if self._snapshot.phase not in {"available", "error"} or not self.has_update:
            return False
        if plan is None and not release.download_url:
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
                bytes_total=plan.download_bytes if plan else download_size(release.size_bytes),
                message=f"正在准备 v{release.version} 增量更新…" if plan else f"正在下载 v{release.version} 安装包…",
            )
        )
        worker = threading.Thread(
            target=self._run_download,
            args=(release, plan, self._cancel_event),
            name="DesktopCompanionUpdateDownload",
            daemon=True,
        )
        try:
            worker.start()
        except RuntimeError as error:
            self._on_download_finished(False, None, str(error), False)
            return False
        return True

    def _run_download(self, release: ReleaseManifest, plan: DeltaUpdatePlan | None, cancel_event: threading.Event) -> None:
        def on_progress(done: int, total: int | None) -> None:
            if not self._stopped:
                self._downloadProgress.emit(done, total)

        try:
            if plan is not None:
                try:
                    path = download_delta_update(release, plan, progress_cb=on_progress, cancel_event=cancel_event)
                except DownloadCancelledError:
                    raise
                except Exception as error:
                    _check_cancelled(cancel_event)
                    if isinstance(error, urllib.error.HTTPError) and error.code == 404:
                        # A release swap can prune the old installer's download URL.
                        try:
                            latest = self._fetch_verified_manifest()
                            if latest.download_url and is_newer_version(latest.version, self.current_version):
                                release = latest
                        except Exception as refresh_error:
                            self._logger.info("Could not refresh release after a missing update object: %s", refresh_error)
                        _check_cancelled(cancel_event)
                    if not release.download_url:
                        raise
                    self._logger.info("Delta update download failed, using installer: %s", error)
                    self._downloadFallback.emit(release)
                else:
                    if self._stopped:
                        shutil.rmtree(path, ignore_errors=True)
                    else:
                        self._downloadFinished.emit(True, path, "", False)
                    return
            path = self._download_installer(
                release,
                self.updates_dir,
                progress_cb=(on_progress if self._download_installer is download_and_verify_installer
                             else throttled_download_progress(on_progress)),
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

    def _on_download_fallback(self, release: ReleaseManifest) -> None:
        if self._stopped or not self._downloading:
            return
        self._delta_plan = None
        self._set_snapshot(replace(
            self._snapshot, release=release, update_mode="full", bytes_downloaded=0,
            bytes_total=download_size(release.size_bytes),
            delta_download_bytes=0, delta_changed_count=0, delta_deleted_count=0,
            message="增量更新不可用，正在下载完整安装包…",
        ))

    def _on_download_progress(self, downloaded: int, total: int | None) -> None:
        if self._stopped or not self._downloading:
            return
        kind = "增量补丁" if self._snapshot.update_mode == "delta" else "安装包"
        if total is not None and total > 0:
            pct = min(100, int(downloaded * 100 / total))
            msg = f"正在下载{kind}：{pct}%（{format_size(downloaded)} / {format_size(total)}）"
        else:
            msg = "正在校验增量文件…" if kind == "增量补丁" else f"正在下载{kind}：{format_size(downloaded)}"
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
            delta = self._snapshot.update_mode == "delta"
            try:
                if delta:
                    info = _path_info(path)
                    if info is None or not stat.S_ISDIR(info.st_mode):
                        raise OSError("增量更新目录不存在。")
                    size = self._snapshot.bytes_total
                else:
                    size = _installer_size(path)
                    if release and release.size_bytes > 0 and size != release.size_bytes:
                        raise OSError("安装包大小校验失败，请重新下载。")
            except (OSError, ValueError) as exc:
                self._set_snapshot(replace(self._snapshot, phase="error", downloaded_path=None,
                                           message=f"下载文件无法使用，请重新下载：{exc}"))
                return
            self._set_snapshot(
                replace(
                    self._snapshot,
                    phase="ready",
                    downloaded_path=path,
                    bytes_downloaded=size if size is not None else self._snapshot.bytes_downloaded,
                    bytes_total=size,
                    message=("增量文件已校验，可以应用更新并重启。" if delta else
                             f"v{release.version if release else ''} 下载并校验通过，可以立即安装。"),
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
        snap = self._snapshot
        if (self._stopped or self._checking or self._applying or snap.phase != "ready"
                or not self.has_update):
            return False
        path = snap.downloaded_path
        delta = snap.update_mode == "delta"
        # Both stateChanged handlers and an injected launcher may re-enter here.
        self._applying = True
        self._set_snapshot(replace(snap, phase="installing", message="正在启动更新助手…"))
        try:
            if delta:
                if self._delta_plan is None or path is None or not (path / "apply_plan.json").is_file():
                    raise FileNotFoundError("增量更新文件不存在。")
                launch_delta_apply_helper(path, current_pid=os.getpid(), relaunch_exe=self._delta_plan.install_dir / _APP_EXE)
            elif path is None or not path.is_file():
                raise FileNotFoundError("安装包文件不存在。")
            elif self._launch_installer is not None:
                self._installer_process = self._launch_installer(path)
            else:
                launch_installer(path, sha256=snap.release.sha256, on_started=self._installer_started)
        except Exception as error:
            self._applying = False
            self._installer_process = None
            self._logger.exception("Failed to start update helper")
            if delta and self._delta_plan is not None:
                # The failed helper may leave its stage behind. A verified retry
                # must create a new directory, never reuse the old payload.
                self._delta_plan = replace(self._delta_plan, staging_dir=self.updates_dir / f"delta-{uuid4().hex}")
            reason = "更新文件不存在" if isinstance(error, FileNotFoundError) else "无法启动更新助手"
            self._set_snapshot(replace(snap, phase="error", downloaded_path=None,
                                       message=f"{reason}，请重新检查更新或下载。"))
            return False
        if delta:
            self.deltaApplyStarted.emit()
        else:
            self._set_snapshot(replace(self._snapshot, message="已启动安装程序，请按引导完成覆盖升级。"))
            self._poll_installer()
        return True

    def _installer_started(self, process: subprocess.Popen) -> None:
        self._installer_process = process

    def _poll_installer(self) -> None:
        if self._stopped:
            return
        process = self._installer_process
        exit_code = process.poll() if process is not None else None
        if process is not None and exit_code is None:
            QTimer.singleShot(500, self, self._poll_installer)
            return
        # A launcher without a handle has handed off the task. Retire this
        # download either way, without inferring installation success.
        self._installer_process = None
        self._applying = False
        if exit_code is None:
            message = "已请求启动安装程序，可重新检查更新。"
        elif exit_code:
            message = f"安装助手异常退出（退出码 {exit_code}），请重新检查更新。"
        else:
            message = "安装助手已退出，可重新检查更新。"
        self._set_snapshot(replace(self._snapshot, phase="idle", downloaded_path=None, message=message))

    def shutdown(self) -> None:
        self._stopped = True
        self._cancel_event.set()
