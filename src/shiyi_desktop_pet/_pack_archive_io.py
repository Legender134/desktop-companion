"""Shared HTTP streaming, filesystem checks and ZIP staging for resource packs."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import io
import logging
import os
from pathlib import Path
import re
import shutil
import stat
from time import monotonic
from typing import BinaryIO
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zipfile


_LOGGER = logging.getLogger(__name__)
_DEVICE_NAME = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", re.I)
_PREVIOUS_PACK = re.compile(r"\.previous-([A-Za-z0-9][A-Za-z0-9_-]{0,63})-([0-9a-fA-F]{8}|[0-9a-fA-F]{10})")
_LEGACY_PREVIOUS_PACK = re.compile(r"\.previous-([A-Za-z0-9][A-Za-z0-9_-]{0,63})-[a-z0-9_]{8}")


def validate_http_url(url: str, *, pack_name: str = "高清资源包") -> str:
    value = url.strip() if isinstance(url, str) else ""
    try:
        parsed = urlsplit(value)
        if (parsed.scheme in {"http", "https"} and parsed.hostname
                and parsed.username is None and parsed.password is None
                and "\\" not in value and not any(ord(ch) <= 32 or ord(ch) == 127 for ch in value)):
            parsed.port  # Reject invalid or out-of-range ports.
            return parsed.geturl()
    except ValueError:
        pass
    raise ValueError(f"无效的{pack_name}下载地址，仅支持 http/https 协议。")


class _HttpRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, validate_http_url(newurl))


def open_http(request: Request, *, timeout: float) -> BinaryIO:
    """Open a validated HTTP request with the same policy on redirects."""
    validate_http_url(request.full_url)
    return build_opener(_HttpRedirectHandler()).open(request, timeout=timeout)


def throttled_download_progress(
    callback: Callable[[int, int], None] | None,
) -> Callable[[int, int], None]:
    """Relay start, finish, and at most ten intermediate updates per second."""
    last_update = float("-inf")
    last_progress: tuple[int, int] | None = None

    def report(done: int, total: int) -> None:
        nonlocal last_update, last_progress
        if callback is None or last_progress == (done, total):
            return
        now = monotonic()
        if done == 0 or 0 < total <= done or now - last_update >= 0.1:
            last_update = now
            last_progress = done, total
            callback(done, total)

    return report


def stream_download(
    response: BinaryIO,
    output: BinaryIO,
    *,
    max_bytes: int,
    expected_size: int = 0,
    progress_cb: Callable[[int, int], None] | None = None,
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
    header_size = 0
    if header.isascii() and header.isdecimal():
        digits = header.lstrip("0")
        if len(digits) > len(str(max_bytes)):
            raise error_type(f"{label}超过下载大小上限。")
        header_size = int(digits or "0")
    if max(expected_size, header_size) > max_bytes:
        raise error_type(f"{label}超过下载大小上限。")
    if expected_size > 0 and header_size > expected_size:
        raise error_type(f"{label}大小校验失败。")
    total = expected_size if expected_size > 0 else header_size
    if disk_path is not None and total > shutil.disk_usage(disk_path).free:
        raise error_type(f"磁盘空间不足，无法保存{label}。")

    downloaded = 0
    hasher = hashlib.sha256()
    limit = min(max_bytes, expected_size) if expected_size > 0 else max_bytes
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
        if expected_size > 0 and downloaded > expected_size:
            raise error_type(f"{label}大小校验失败。")
        if disk_path is not None and len(chunk) > shutil.disk_usage(disk_path).free:
            raise error_type(f"磁盘空间不足，无法保存{label}。")
        output.write(chunk)
        hasher.update(chunk)
        if progress_cb is not None:
            progress_cb(downloaded, total)
    if expected_size > 0 and downloaded != expected_size:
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


def safe_extract_zip(
    zip_path: Path, destination: Path, *, max_entries: int, max_bytes: int,
    root_name: str = "", flat: bool = False, strip_each_root: bool = False,
    forbidden_names: tuple[str, ...] = (), check_cancelled: Callable[[], None] | None = None,
    label: str = "资源包",
) -> None:
    """Validate the entire archive, then extract regular files into fresh staging."""
    zip_path = contained_path(zip_path.parent, zip_path.name)
    source_info = path_info(zip_path)
    if source_info is None or not stat.S_ISREG(source_info.st_mode):
        raise ValueError(f"{label}压缩文件无效。")
    with zipfile.ZipFile(zip_path) as archive:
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
