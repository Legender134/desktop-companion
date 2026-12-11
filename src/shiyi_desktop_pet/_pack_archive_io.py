"""Shared HTTP streaming, filesystem checks and ZIP staging for resource packs."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from dataclasses import dataclass, replace
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
from time import monotonic
from typing import BinaryIO
from urllib.error import URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4
import zipfile


_LOGGER = logging.getLogger(__name__)
_DEVICE_NAME = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", re.I)
_PREVIOUS_PACK = re.compile(r"\.previous-([A-Za-z0-9][A-Za-z0-9_-]{0,63})-([0-9a-fA-F]{8}|[0-9a-fA-F]{10})")
_LEGACY_PREVIOUS_PACK = re.compile(r"\.previous-([A-Za-z0-9][A-Za-z0-9_-]{0,63})-[a-z0-9_]{8}")
_INSTALL_JOURNAL = re.compile(r"\.install-([A-Za-z0-9][A-Za-z0-9_-]{0,63})-([0-9a-f]{32})\.json")
_REMOVAL_JOURNAL = re.compile(r"\.removal-([A-Za-z0-9][A-Za-z0-9_-]{0,63})-([0-9a-f]{32})\.json")
_RECOVERY_DIRECTORY = re.compile(r"\.(?:previous|rejected|retiring)-([A-Za-z0-9][A-Za-z0-9_-]{0,63})-[0-9a-f]{32}")
PACK_RECEIPT_NAME = ".pack-receipt.json"
MAX_PACK_RECORD_BYTES = 16 * 1024
_MAX_PACK_CONTENT_BYTES = 8192 * 1024 * 1024
_MOVEFILE_REPLACE_EXISTING = 0x1
_MOVEFILE_WRITE_THROUGH = 0x8

if os.name == "nt":
    from ctypes import wintypes

    _move_file_ex = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
    _move_file_ex.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    _move_file_ex.restype = wintypes.BOOL


def _unsafe_url_text(value: str) -> bool:
    return "\\" in value or any(ord(ch) <= 32 or ord(ch) == 127 for ch in value)


def validate_http_url(url: str, *, pack_name: str = "高清资源包") -> str:
    value = url.strip() if isinstance(url, str) else ""
    try:
        parsed = urlsplit(value)
        if (parsed.scheme in {"http", "https"} and parsed.hostname
                and parsed.username is None and parsed.password is None
                and not _unsafe_url_text(value)):
            if parsed.port != 0:  # Also raises for malformed or out-of-range ports.
                return parsed.geturl()
    except ValueError:
        pass
    raise ValueError(f"无效的{pack_name}下载地址，仅支持 http/https 协议。")


def _http_origin(url: str) -> tuple[str, str | None, int]:
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def _checked_http_hop(source: str, destination: str) -> str:
    destination = validate_http_url(destination)
    if urlsplit(source).scheme == "https" and urlsplit(destination).scheme != "https":
        raise ValueError("不允许从 HTTPS 降级到 HTTP。")
    return destination


def catalog_http_url(source: str, value: object, *, pack_name: str = "资源包") -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text or text.startswith("//") or _unsafe_url_text(text):
        raise ValueError(f"无效的{pack_name}下载地址。")
    return _checked_http_hop(source, urljoin(source, text))


def response_http_url(response: BinaryIO, requested_url: str) -> str:
    """Use the actual source of a catalog when applying its asset URL policy."""
    geturl = getattr(response, "geturl", None)
    final = geturl() if callable(geturl) else None
    return _checked_http_hop(requested_url, final) if isinstance(final, str) else requested_url


class _HttpRedirectHandler(HTTPRedirectHandler):
    def __init__(self, *, same_origin: bool = False) -> None:
        self._same_origin = same_origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            destination = _checked_http_hop(req.full_url, newurl)
            same_origin = _http_origin(req.full_url) == _http_origin(destination)
            if not same_origin and (self._same_origin or req.data is not None):
                raise ValueError("不允许向其他站点转发请求。")
        except ValueError as error:
            if fp is not None:
                fp.close()
            raise URLError(str(error)) from error
        if self._same_origin and code in (307, 308) and req.get_method() == "POST":
            return Request(destination, data=req.data, headers=req.headers, method="POST")
        redirect = super().redirect_request(req, fp, code, msg, headers, destination)
        if redirect is not None and not same_origin:
            for name in ("Authorization", "Proxy-authorization", "Cookie"):
                redirect.remove_header(name)
        return redirect


def open_http(request: Request, *, timeout: float, same_origin: bool = False) -> BinaryIO:
    """Open a validated HTTP request with the same policy on redirects."""
    validate_http_url(request.full_url)
    return build_opener(_HttpRedirectHandler(same_origin=same_origin)).open(request, timeout=timeout)


def download_size(value: object) -> int | None:
    """Translate an omitted or legacy nonpositive download size into unknown."""
    try:
        size = int(value) if type(value) in (int, str) else 0
    except ValueError:
        return None
    return size if size > 0 else None


def throttled_download_progress(
    callback: Callable[[int, int | None], None] | None,
) -> Callable[[int, int | None], None]:
    """Relay start, finish, and at most ten intermediate updates per second."""
    last_update = float("-inf")
    last_progress: tuple[int, int | None] | None = None

    def report(done: int, total: int | None) -> None:
        nonlocal last_update, last_progress
        if callback is None or last_progress == (done, total):
            return
        now = monotonic()
        if done == 0 or (total is not None and 0 < total <= done) or now - last_update >= 0.1:
            last_update = now
            last_progress = done, total
            callback(done, total)

    return report


def stream_download(
    response: BinaryIO,
    output: BinaryIO,
    *,
    max_bytes: int,
    expected_size: int | None = None,
    progress_cb: Callable[[int, int | None], None] | None = None,
    check_cancelled: Callable[[], None] | None = None,
    disk_path: Path | None = None,
    chunk_size: int = 64 * 1024,
    label: str = "下载文件",
    error_type: type[Exception] = ValueError,
) -> tuple[int, str]:
    """Copy a response with limits checked before writing each chunk."""
    geturl = getattr(response, "geturl", None)
    final_url = geturl() if callable(geturl) else None
    if isinstance(final_url, str):
        try:
            validate_http_url(final_url, pack_name=label)
        except ValueError as error:
            raise error_type(str(error)) from error
    header = str(getattr(response, "headers", {}).get("Content-Length", "")).strip()
    expected_size = download_size(expected_size)
    header_size = None
    if header.isascii() and header.isdecimal():
        digits = header.lstrip("0")
        if len(digits) > len(str(max_bytes)):
            raise error_type(f"{label}超过下载大小上限。")
        header_size = int(digits or "0")
    if any(size is not None and size > max_bytes for size in (expected_size, header_size)):
        raise error_type(f"{label}超过下载大小上限。")
    if expected_size is not None and header_size is not None and header_size != expected_size:
        raise error_type(f"{label}大小校验失败。")
    total = expected_size if expected_size is not None else header_size
    if disk_path is not None:
        free = shutil.disk_usage(disk_path).free
        if total is not None and total > free:
            raise error_type(f"磁盘空间不足，无法保存{label}。")

    downloaded = 0
    hasher = hashlib.sha256()
    limit = total if total is not None else max_bytes
    while True:
        if check_cancelled is not None:
            check_cancelled()
        chunk = response.read(min(chunk_size, limit - downloaded + 1))
        if check_cancelled is not None:
            check_cancelled()
        if not chunk:
            break
        downloaded += len(chunk)
        if downloaded > max_bytes:
            raise error_type(f"{label}超过下载大小上限。")
        if total is not None and downloaded > total:
            raise error_type(f"{label}大小校验失败。")
        if disk_path is not None and len(chunk) > shutil.disk_usage(disk_path).free:
            raise error_type(f"磁盘空间不足，无法保存{label}。")
        output.write(chunk)
        hasher.update(chunk)
        if progress_cb is not None:
            progress_cb(downloaded, total)
    if total is not None and downloaded != total:
        raise error_type(f"{label}大小校验失败。")
    return downloaded, hasher.hexdigest()


def read_bounded(
    response: BinaryIO, max_bytes: int, *, label: str = "响应数据", error_type: type[Exception] = ValueError,
) -> bytes:
    with io.BytesIO() as output:
        stream_download(response, output, max_bytes=max_bytes, label=label, error_type=error_type)
        return output.getvalue()


def path_info(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"路径不能包含链接或重解析点：{path}")
    return info


def checked_directory(path: Path, *, create: bool = False) -> Path:
    directory = Path(path).absolute()
    if ".." in directory.parts:
        raise ValueError(f"目录路径无效：{path}")
    for parent in (*reversed(directory.parents), directory):
        info = path_info(parent)
        if info is None and create:
            parent.mkdir(exist_ok=True)
            info = path_info(parent)
        if info is not None and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"目录路径无效：{parent}")
    return directory


def _safe_component(part: str) -> bool:
    return (
        isinstance(part, str) and 1 <= len(part) <= 255 and not part.endswith((".", " "))
        and not any(ord(ch) < 32 or 0xD800 <= ord(ch) <= 0xDFFF or ch in '<>:"/\\|?*' for ch in part)
        and not _DEVICE_NAME.fullmatch(part.split(".", 1)[0].rstrip(" "))
    )


def contained_path(root: Path, *parts: str) -> Path:
    """Check a descendant and all of its ancestors without following links."""
    if not parts or not all(_safe_component(part) for part in parts):
        raise ValueError("子路径包含非法文件名。")
    root = checked_directory(root)
    target = root.joinpath(*parts)
    if not target.is_relative_to(root):
        raise ValueError("子路径超出根目录。")
    checked_directory(target.parent)
    path_info(target)
    return target


def _zip_path(info: zipfile.ZipInfo, label: str) -> tuple[tuple[str, ...], bool]:
    original = info.orig_filename.replace("\\", "/")
    directory = original.endswith("/")
    mode = info.external_attr >> 16
    kind = stat.S_IFMT(mode)
    if (kind not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
            or mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
            or info.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"{label}包含不安全的文件类型：{info.orig_filename}")
    parts = tuple((original[:-1] if directory else original).split("/"))
    if not all(_safe_component(part) for part in parts):
        raise ValueError(f"{label}包含非法路径：{info.orig_filename}")
    return parts, directory


def _register_zip_path(
    paths: dict[tuple[str, ...], tuple[tuple[str, ...], bool, bool]],
    parts: tuple[str, ...], directory: bool, label: str,
) -> None:
    folded = tuple(part.casefold() for part in parts)
    for index in range(1, len(parts) + 1):
        key, prefix = folded[:index], parts[:index]
        explicit = index == len(parts)
        is_directory = directory or not explicit
        previous = paths.get(key)
        if previous is not None:
            spelling, was_directory, was_explicit = previous
            if spelling != prefix or was_directory != is_directory or (explicit and was_explicit):
                raise ValueError(f"{label}包含重复或冲突的路径：{'/'.join(parts)}")
        if previous is None or explicit:
            paths[key] = (prefix, is_directory, explicit)


def _backup_size(directory: Path) -> int:
    info = path_info(directory)
    if info is None:
        return 0
    checked_directory(directory)

    def fail(error: OSError) -> None:
        raise error

    total = 0
    for root, dirs, files in os.walk(directory, onerror=fail, followlinks=False):
        for name in dirs:
            checked_directory(Path(root) / name)
        for name in files:
            entry = path_info(Path(root) / name)
            if entry is None or not stat.S_ISREG(entry.st_mode):
                raise ValueError(f"无法确认回滚空间：{Path(root) / name}")
            total += entry.st_size
    return total


def _check_extraction_space(
    archive: Path, archive_bytes: int, staging_parent: Path, expanded_bytes: int,
    existing_dir: Path | None, label: str,
) -> None:
    volumes: dict[int, tuple[Path, int, int]] = {}

    def add(path: Path, required: int, on_disk: int = 0) -> None:
        volume = path.stat().st_dev
        probe, total, occupied = volumes.get(volume, (path, 0, 0))
        volumes[volume] = probe, total + required, occupied + on_disk

    add(archive.parent, archive_bytes, archive_bytes)
    add(staging_parent, expanded_bytes)
    if existing_dir is not None:
        add(existing_dir.parent, _backup_size(existing_dir))
    for path, required, on_disk in volumes.values():
        # The existing ZIP already reduces free space on its volume.
        if required > shutil.disk_usage(path).free + on_disk:
            raise ValueError(f"磁盘空间不足，无法同时保留{label}压缩包、解压内容和回滚空间。")


def _open_bounded_zip(handle: BinaryIO, max_entries: int, label: str) -> zipfile.ZipFile:
    # ZipFile materializes the complete central directory in its constructor.
    # Its trailer reader also handles ZIP64 without reading that directory.
    trailer = zipfile._EndRecData(handle)
    if trailer is None:
        raise zipfile.BadZipFile("File is not a zip file")
    if trailer[zipfile._ECD_ENTRIES_TOTAL] > max_entries or trailer[zipfile._ECD_SIZE] > 16 * 1024**2:
        raise ValueError(f"{label} exceeds archive limits")
    return zipfile.ZipFile(handle)


def safe_extract_zip(
    zip_path: Path, destination: Path, *, max_entries: int, max_bytes: int,
    max_member_bytes: int | None = None, existing_dir: Path | None = None,
    expected_expanded_size: int | None = None,
    root_name: str = "", flat: bool = False, strip_each_root: bool = False,
    forbidden_names: tuple[str, ...] = (), check_cancelled: Callable[[], None] | None = None,
    label: str = "资源包",
) -> None:
    """Validate the entire archive, then extract regular files into fresh staging."""
    zip_path = contained_path(zip_path.parent, zip_path.name)
    source_info = path_info(zip_path)
    if source_info is None or not stat.S_ISREG(source_info.st_mode):
        raise ValueError(f"{label}压缩文件无效。")
    with zip_path.open("rb") as handle, _open_bounded_zip(handle, max_entries, label) as archive:
        infos = archive.infolist()
        if len(infos) > max_entries or sum(info.file_size for info in infos) > max_bytes:
            raise ValueError(f"{label} exceeds archive limits")
        entries = []
        raw_paths = {}
        forbidden = frozenset(name.casefold() for name in forbidden_names)
        for info in infos:
            if check_cancelled is not None:
                check_cancelled()
            parts, directory = _zip_path(info, label)
            if max_member_bytes is not None and info.file_size > max_member_bytes:
                raise ValueError(f"{label}单个文件超过大小上限：{info.orig_filename}")
            if any(part.casefold() in forbidden for part in parts):
                raise ValueError(f"{label}不能包含安装收据等保留文件：{info.orig_filename}")
            _register_zip_path(raw_paths, parts, directory, label)
            entries.append((info, parts, directory))
        files = [parts for _, parts, directory in entries if not directory]
        if not files:
            raise ValueError(f"{label}压缩文件为空。")

        strip_root = bool(root_name) and (
            strip_each_root or all(len(parts) > 1 and parts[0] == root_name for parts in files)
        )
        paths = {}
        targets = []
        for info, parts, directory in entries:
            if strip_root and parts[0] == root_name and (directory or len(parts) > 1):
                parts = parts[1:]
            if not parts:
                continue
            _register_zip_path(paths, parts, directory, label)
            if not directory:
                if flat and len(parts) != 1:
                    raise ValueError(f"{label}不支持嵌套文件：{info.orig_filename}")
                targets.append((info, parts))

        destination = contained_path(destination.parent, destination.name)
        expanded = sum(info.file_size for info, _ in targets)
        if expected_expanded_size is not None and expanded != expected_expanded_size:
            raise ValueError(f"{label}解压大小校验失败。")
        _check_extraction_space(
            zip_path, source_info.st_size, destination.parent, expanded, existing_dir, label,
        )
        destination.mkdir()
        extracted = 0
        for info, parts in targets:
            if check_cancelled is not None:
                check_cancelled()
            target = contained_path(destination, *parts)
            checked_directory(target.parent, create=True)
            with archive.open(info) as src, target.open("xb") as dst:
                while True:
                    if check_cancelled is not None:
                        check_cancelled()
                    chunk = src.read(min(64 * 1024, max_bytes - extracted + 1))
                    if not chunk:
                        break
                    extracted += len(chunk)
                    if extracted > max_bytes:
                        raise ValueError(f"{label} exceeds extraction limit")
                    dst.write(chunk)


def previous_pack_path(root: Path, pack_id: str, token: str) -> Path:
    name = f".previous-{pack_id}-{token}"
    if not _PREVIOUS_PACK.fullmatch(name):
        raise ValueError(f"资源包备份目录名无效：{name}")
    return contained_path(root, name)


def sync_pack_directory(path: Path) -> None:
    """Flush rename metadata where the OS supports syncing a directory handle."""
    if os.name == "nt":
        return
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as error:
        _LOGGER.warning("Could not flush directory %s: %s", path, error)


def durable_pack_replace(source: Path, destination: Path) -> None:
    """Publish a pre-flushed file or a directory with a same-volume rename."""
    if os.name == "nt":
        flags = _MOVEFILE_REPLACE_EXISTING | _MOVEFILE_WRITE_THROUGH
        if not _move_file_ex(os.fspath(source), os.fspath(destination), flags):
            raise ctypes.WinError(ctypes.get_last_error())
        return
    source.replace(destination)
    sync_pack_directory(destination.parent)
    if source.parent != destination.parent:
        sync_pack_directory(source.parent)


def write_pack_record(path: Path, payload: dict) -> None:
    temporary = path.with_name(f".pack-record-{uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as record:
            json.dump(payload, record, allow_nan=False)
            record.flush()
            os.fsync(record.fileno())
        durable_pack_replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_pack_record(path: Path) -> dict:
    info = path_info(path)
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_size > MAX_PACK_RECORD_BYTES:
        raise ValueError(f"Invalid pack record: {path}")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as record:
        if not os.path.samestat(info, os.fstat(record.fileno())):
            raise ValueError(f"Pack record changed: {path}")
        data = record.read(MAX_PACK_RECORD_BYTES + 1)
    if len(data) > MAX_PACK_RECORD_BYTES:
        raise ValueError(f"Pack record exceeds size limit: {path}")
    payload = json.loads(data.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"Invalid pack record: {path}")
    return payload


def valid_install_transaction_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def _directory_identity(path: Path) -> tuple[int, int, int] | None:
    # Windows lstat can omit the inode. stat on a checked ordinary directory
    # opens a handle to retrieve the actual volume, file ID and creation time.
    info = path_info(path)
    if info is None:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Pack directory is occupied: {path}")
    actual = path.stat()
    if not actual.st_ino:
        raise ValueError(f"Pack directory has no stable file ID: {path}")
    return actual.st_dev, actual.st_ino, getattr(actual, "st_birthtime_ns", 0)


def _recorded_identity(value: object) -> tuple[int, int, int]:
    if (not isinstance(value, list) or len(value) != 3
            or not all(type(item) is int and item >= 0 for item in value) or value[1] == 0):
        raise ValueError("Invalid pack directory identity")
    return tuple(value)


def _delete_owned_directory(path: Path, expected: tuple[int, int, int] | None) -> None:
    checked_directory(path.parent)
    identity = _directory_identity(path)
    if identity is not None:
        if identity != expected:
            raise ValueError(f"Pack cleanup path is occupied: {path}")
        shutil.rmtree(path)
        sync_pack_directory(path.parent)


@dataclass(frozen=True)
class PackRemovalJournal:
    directory: Path
    token: str
    identity: tuple[int, int, int]
    standalone: bool = False
    previous_settings_digest: str | None = None

    @property
    def path(self) -> Path:
        return self.directory.with_name(f".removal-{self.directory.name}-{self.token}.json")

    @property
    def removed(self) -> Path:
        return self.directory.with_name(f".removed-{self.directory.name}-{self.token}")

    @classmethod
    def begin(cls, directory: Path, *, token: str | None = None, standalone: bool = False) -> PackRemovalJournal:
        identity = _directory_identity(directory)
        if identity is None:
            raise FileNotFoundError(directory)
        journal = cls(directory, token or uuid4().hex, identity, standalone)
        journal.write()
        return journal

    @classmethod
    def load(cls, directory: Path, token: str, record: Path) -> PackRemovalJournal:
        payload = read_pack_record(record)
        identity = _recorded_identity(payload.get("identity"))
        standalone = payload.get("standalone")
        digest = payload.get("previous_settings_digest")
        if (payload.get("version") != 1 or type(standalone) is not bool or "previous_settings_digest" not in payload
                or (digest not in (None, "") and (
                    not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                ))
                or (standalone and digest is not None)):
            raise ValueError("Invalid pack removal journal")
        return cls(directory, token, identity, standalone, digest)

    def write(self) -> None:
        write_pack_record(self.path, {
            "version": 1, "identity": self.identity, "standalone": self.standalone,
            "previous_settings_digest": self.previous_settings_digest,
        })

    def bind_settings(self, previous_digest: str) -> None:
        replace(self, previous_settings_digest=previous_digest).write()

    def finish(self, *, committed: bool) -> None:
        checked_directory(self.directory.parent)
        if committed:
            _delete_owned_directory(self.removed, self.identity)
        else:
            original = _directory_identity(self.directory)
            removed = _directory_identity(self.removed)
            if original is None and removed == self.identity:
                durable_pack_replace(self.removed, self.directory)
            elif original != self.identity or removed is not None:
                raise ValueError(f"Cannot restore uncommitted pack removal: {self.directory}")
        self.path.unlink(missing_ok=True)
        sync_pack_directory(self.directory.parent)


def pack_content_digest(root: Path, check_cancelled: Callable[[], None] | None = None) -> tuple[str, int]:
    """Hash the complete inventory without reading untrusted reparse targets."""
    root = checked_directory(root)
    digest = hashlib.sha256()
    total = 0
    directories: list[tuple[Path, os.stat_result]] = []

    def fail_walk(error: OSError) -> None:
        raise error

    def add_path(path: Path, kind: bytes) -> None:
        relative_name = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(kind + len(relative_name).to_bytes(4, "big") + relative_name)

    def unchanged(before: os.stat_result, after: os.stat_result) -> bool:
        # Windows fstat reports change time while path stat can report creation
        # time in st_ctime. The birth fields have the same meaning in both APIs.
        def identity_time(info: os.stat_result) -> int:
            return getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else info.st_ctime_ns

        return (os.path.samestat(before, after) and before.st_size == after.st_size
                and before.st_mtime_ns == after.st_mtime_ns and identity_time(before) == identity_time(after))

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    for directory_name, children, names in os.walk(root, onerror=fail_walk, followlinks=False):
        directory = checked_directory(Path(directory_name))
        directories.append((directory, directory.stat()))
        add_path(directory, b"D")
        children.sort()
        for child in children:
            checked_directory(directory / child)
        for name in sorted(names):
            if check_cancelled is not None:
                check_cancelled()
            if directory == root and name == PACK_RECEIPT_NAME:
                continue
            path = directory / name
            info = path_info(path)
            if info is None or not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Unexpected file while verifying installed pack: {path}")
            add_path(path, b"F")
            file_digest = hashlib.sha256()
            size = 0
            with os.fdopen(os.open(path, flags), "rb") as stream:
                opened = os.fstat(stream.fileno())
                if not unchanged(info, opened):
                    raise ValueError(f"Pack file changed before verification: {path}")
                while chunk := stream.read(1024 * 1024):
                    if check_cancelled is not None:
                        check_cancelled()
                    size += len(chunk)
                    total += len(chunk)
                    if size > info.st_size or total > _MAX_PACK_CONTENT_BYTES:
                        raise ValueError("Pack exceeds verified content size")
                    file_digest.update(chunk)
                after_read = os.fstat(stream.fileno())
                if (size != info.st_size or not unchanged(opened, after_read)
                        or opened.st_ctime_ns != after_read.st_ctime_ns):
                    raise ValueError(f"Pack file changed during verification: {path}")
            current = path_info(path)
            if current is None or not unchanged(info, current):
                raise ValueError(f"Pack file was replaced during verification: {path}")
            digest.update(size.to_bytes(8, "big") + file_digest.digest())
    for directory, before in directories:
        checked_directory(directory)
        if not unchanged(before, directory.stat()):
            raise ValueError(f"Pack inventory changed during verification: {directory}")
    return digest.hexdigest(), total


@dataclass(frozen=True, slots=True)
class InstallSettingsState:
    """Install commits recorded by the atomic INI and its exact digest."""

    transaction_id: str
    digest: str
    previous_transaction_ids: frozenset[str] = frozenset()

    def proves_commit(self, transaction_id: str) -> bool:
        return transaction_id == self.transaction_id or transaction_id in self.previous_transaction_ids


@dataclass(frozen=True, slots=True)
class PackSwapJournal:
    """Describe one install's candidate, predecessor, receipt and settings commit."""

    directory: Path
    transaction_id: str
    candidate: tuple[int, int, int]
    predecessor: tuple[int, int, int] | None
    receipt: dict[str, str | int]
    content_sha256: str
    previous_settings_digest: str | None = None
    standalone_commit: bool = False
    phase: str = "pending"

    @property
    def path(self) -> Path:
        return self.directory.with_name(f".install-{self.directory.name}-{self.transaction_id}.json")

    @property
    def backup(self) -> Path:
        return self.directory.with_name(f".previous-{self.directory.name}-{self.transaction_id}")

    @property
    def rejected(self) -> Path:
        return self.directory.with_name(f".rejected-{self.directory.name}-{self.transaction_id}")

    @property
    def retirement(self) -> Path:
        return self.directory.with_name(f".retiring-{self.directory.name}-{self.transaction_id}")

    @classmethod
    def begin(
        cls, directory: Path, staged: Path, receipt: dict[str, str | int], content_sha256: str,
    ) -> PackSwapJournal:
        if any(journal_target == directory for journal_target, _, _ in _pack_install_journals(directory.parent)):
            raise OSError("资源包仍需恢复，请稍后重试。")
        candidate = _directory_identity(staged)
        if candidate is None:
            raise FileNotFoundError(staged)
        transaction_id = uuid4().hex
        journal = cls(directory, transaction_id, candidate, _directory_identity(directory),
                      {**receipt, "transaction_id": transaction_id}, content_sha256)
        journal.write()
        return journal

    def write(self) -> None:
        write_pack_record(self.path, {
            "version": 1,
            "candidate": self.candidate,
            "predecessor": self.predecessor,
            "receipt": self.receipt,
            "content_sha256": self.content_sha256,
            "previous_settings_digest": self.previous_settings_digest,
            "standalone_commit": self.standalone_commit,
            "phase": self.phase,
        })

    @classmethod
    def load(cls, directory: Path, transaction_id: str, path: Path) -> PackSwapJournal:
        payload = read_pack_record(path)
        receipt = payload.get("receipt")
        content_sha256 = payload.get("content_sha256")
        previous_settings_digest = payload.get("previous_settings_digest")
        standalone_commit = payload.get("standalone_commit")
        phase = payload.get("phase", "pending")

        predecessor = payload.get("predecessor")
        if (payload.get("version") != 1 or "previous_settings_digest" not in payload or not isinstance(receipt, dict)
                or receipt.get("transaction_id") != transaction_id
                or not isinstance(receipt.get("sha256"), str)
                or re.fullmatch(r"[0-9a-f]{64}", receipt["sha256"]) is None
                or any(type(receipt.get(key)) is not int or receipt[key] < 0
                       for key in ("size_bytes", "installed_size_bytes"))
                or not isinstance(content_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", content_sha256) is None
                or (previous_settings_digest not in (None, "") and (
                    not isinstance(previous_settings_digest, str)
                    or re.fullmatch(r"[0-9a-f]{64}", previous_settings_digest) is None
                ))
                or type(standalone_commit) is not bool or (standalone_commit and previous_settings_digest is not None)
                or phase not in ("pending", "retiring", "rolled_back")
                or (phase == "retiring" and predecessor is None)
                or (phase == "rolled_back" and standalone_commit)):
            raise ValueError("Invalid pack install journal")
        return cls(directory, transaction_id, _recorded_identity(payload.get("candidate")),
                   None if predecessor is None else _recorded_identity(predecessor),
                   receipt, content_sha256, previous_settings_digest, standalone_commit, phase)

    def with_settings(self, previous_digest: str) -> PackSwapJournal:
        bound = replace(self, previous_settings_digest=previous_digest)
        bound.write()
        return bound

    def commit_standalone(self) -> PackSwapJournal:
        committed = replace(self, standalone_commit=True)
        committed.write()
        return committed

    def can_rollback(self, settings: InstallSettingsState | None) -> bool:
        return (
            self.phase == "pending" and not self.standalone_commit
            and not (settings is not None and settings.proves_commit(self.transaction_id))
            and (self.previous_settings_digest is None or (
                settings is not None and settings.digest == self.previous_settings_digest
            ))
        )

    def finish(self, can_retire: Callable[[Path, Path], bool], *, verify_content: bool = True) -> None:
        if self.phase == "rolled_back":
            raise ValueError("Cannot finish a rolled-back pack install")
        backup = _directory_identity(self.backup)
        if (_directory_identity(self.directory) != self.candidate
                or read_pack_record(self.directory / PACK_RECEIPT_NAME) != self.receipt
                or _directory_identity(self.rejected) is not None
                or (backup is not None and backup != self.predecessor)):
            raise ValueError("Cannot confirm the installed pack and its rollback copy")
        if self.phase == "pending" and (
            _directory_identity(self.retirement) is not None
            or (backup is not None and not can_retire(self.backup, self.directory))
        ):
            raise ValueError("Cannot verify the predecessor for retirement")
        if verify_content:
            content = pack_content_digest(self.directory)
            if (content != (self.content_sha256, self.receipt["installed_size_bytes"])
                    or _directory_identity(self.directory) != self.candidate
                    or _directory_identity(self.backup) != backup
                    or read_pack_record(self.directory / PACK_RECEIPT_NAME) != self.receipt):
                raise ValueError("Installed pack bytes changed after validation")
        if self.phase == "pending" and backup is not None:
            # Both directories were verified. Record permission to finish
            # deletion before changing or deleting the predecessor's files.
            replace(self, phase="retiring").write()
        if backup is not None:
            if _directory_identity(self.backup) != backup or _directory_identity(self.retirement) is not None:
                raise ValueError("Pack retirement directories changed")
            durable_pack_replace(self.backup, self.retirement)
        if self.phase == "retiring" or backup is not None:
            _delete_owned_directory(self.retirement, self.predecessor)
        self.remove_record()

    def rollback(self) -> PackSwapJournal | None:
        if self.phase != "pending" or self.standalone_commit or _directory_identity(self.retirement) is not None:
            raise ValueError("Cannot roll back a pack install during retirement")
        target, backup = _directory_identity(self.directory), _directory_identity(self.backup)
        rejected = _directory_identity(self.rejected)
        if rejected is not None and rejected != self.candidate:
            raise ValueError("Rejected pack path is occupied")
        if target == self.candidate and backup == self.predecessor and rejected is None:
            durable_pack_replace(self.directory, self.rejected)
            rejected = self.candidate
            target = None
        if target is None and backup is not None and backup == self.predecessor:
            durable_pack_replace(self.backup, self.directory)
            target, backup = backup, None
        if target != self.predecessor or backup is not None:
            raise ValueError("Cannot identify the original pack for rollback")
        if rejected is None:
            self.remove_record()
            return None
        rolled_back = replace(self, phase="rolled_back")
        rolled_back.write()
        return rolled_back

    def finish_rollback(self) -> None:
        if (self.phase != "rolled_back" or _directory_identity(self.backup) is not None
                or _directory_identity(self.retirement) is not None):
            raise ValueError("Cannot confirm the rolled-back pack")
        _delete_owned_directory(self.rejected, self.candidate)
        self.remove_record()

    def remove_record(self) -> None:
        self.path.unlink(missing_ok=True)
        sync_pack_directory(self.path.parent)


def _pack_install_journals(root: Path) -> list[tuple[Path, str, Path]]:
    journals = []
    for path in root.iterdir():
        match = _INSTALL_JOURNAL.fullmatch(path.name)
        if match is not None:
            journals.append((root / match[1], match[2], path))
    return journals


def inspect_pack_recovery_artifacts(
    root: Path, *, child_namespace: Callable[[str], bool] | None = None,
) -> frozenset[Path]:
    """Narrow an inaccessible namespace guard using names and file metadata only."""
    try:
        root = checked_directory(root)
        entries = tuple(root.iterdir())
    except (OSError, ValueError):
        return frozenset({root})

    blocked: set[Path] = set()
    for path in entries:
        match = (_INSTALL_JOURNAL.fullmatch(path.name) or _REMOVAL_JOURNAL.fullmatch(path.name)
                 or _RECOVERY_DIRECTORY.fullmatch(path.name)
                 or _PREVIOUS_PACK.fullmatch(path.name) or _LEGACY_PREVIOUS_PACK.fullmatch(path.name))
        if match is not None:
            blocked.add(root / match[1])
            continue
        if path.name.casefold().startswith((".install-", ".previous-", ".rejected-", ".retiring-", ".removal-")):
            return frozenset({root})
        try:
            info = path_info(path)
        except (OSError, ValueError):
            blocked.add(path)
            continue
        if child_namespace is not None and child_namespace(path.name) and info is not None and stat.S_ISDIR(info.st_mode):
            blocked.update(inspect_pack_recovery_artifacts(path))
    return frozenset(blocked)


def _recover_pack_removals(
    root: Path, settings: InstallSettingsState | None, busy: Callable[[Path], bool],
) -> set[Path]:
    blocked = set()
    for record in root.iterdir():
        match = _REMOVAL_JOURNAL.fullmatch(record.name)
        if match is None:
            continue
        target = root / match[1]
        committed = False
        try:
            journal = PackRemovalJournal.load(target, match[2], record)
            digest = journal.previous_settings_digest
            committed = journal.standalone or (digest is not None and settings is not None
                                               and settings.proves_commit(journal.token))
            if not committed:
                if busy(target):
                    blocked.add(target)
                    continue
                if digest is not None and (settings is None or settings.digest != digest):
                    raise ValueError("Pack removal journal and settings commit disagree")
            journal.finish(committed=committed)
        except (OSError, ValueError, RecursionError) as error:
            _LOGGER.warning("Preserving unresolved pack removal %s: %s", record, error)
            if not committed:
                blocked.add(target)
    return blocked


def recover_pack_install_journals(
    root: Path, *, settings: InstallSettingsState | None,
    can_retire: Callable[[Path, Path], bool],
    busy: Callable[[Path], bool],
) -> frozenset[Path]:
    """Reconcile removals and installs before the registry can read their targets."""
    try:
        root = checked_directory(root)
        blocked = _recover_pack_removals(root, settings, busy)
        journals = _pack_install_journals(root)
    except FileNotFoundError:
        return frozenset()
    except (OSError, ValueError) as error:
        _LOGGER.warning("Could not inspect pack install journals in %s: %s", root, error)
        return frozenset({root})
    targets = set()
    for target, _, _ in journals:
        if target in targets:
            _LOGGER.warning("Preserving conflicting install journals for %s", target)
            blocked.add(target)
        targets.add(target)
    for target, transaction_id, path in journals:
        if target in blocked:
            continue
        if busy(target):
            blocked.add(target)
            continue
        try:
            checked_directory(target.parent)
            journal = PackSwapJournal.load(target, transaction_id, path)
            if journal.phase == "rolled_back":
                journal.finish_rollback()
            elif (journal.phase == "retiring" or journal.standalone_commit
                  or (settings is not None and settings.proves_commit(transaction_id))):
                journal.finish(can_retire)
            elif journal.can_rollback(settings):
                rolled_back = journal.rollback()
                if rolled_back is not None:
                    rolled_back.finish_rollback()
            else:
                raise ValueError("Pack journal and settings commit disagree")
        except (OSError, ValueError, RecursionError) as error:
            _LOGGER.warning("Preserving unresolved pack install %s: %s", path, error)
            blocked.add(target)
    return frozenset(blocked)


def cleanup_pack_staging(
    root: Path, *, can_retire: Callable[[Path, Path], bool], remove_temp: bool = False,
    legacy_suffix: bool = False,
) -> None:
    """Remove interrupted staging and retire backups with confirmed successors."""
    try:
        root = checked_directory(root)
        entries = list(root.iterdir())
    except FileNotFoundError:
        return
    except (OSError, ValueError) as error:
        _LOGGER.warning("Could not inspect pack staging in %s: %s", root, error)
        return
    for path in entries:
        match = _PREVIOUS_PACK.fullmatch(path.name)
        if match is None and legacy_suffix:
            match = _LEGACY_PREVIOUS_PACK.fullmatch(path.name)
        temporary = remove_temp and path.name.casefold() == ".tmp"
        if match is None and not temporary:
            continue
        try:
            info = path_info(path)
            if info is None or not stat.S_ISDIR(info.st_mode):
                continue
            if temporary:
                shutil.rmtree(path)
            elif match is not None:
                target = contained_path(root, match[1])
                if target.is_dir() and can_retire(path, target):
                    shutil.rmtree(path)
        except (OSError, ValueError) as error:
            _LOGGER.warning("Could not clean pack staging %s: %s", path, error)
