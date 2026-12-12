"""Retire one verified file while holding its identity and any required copy."""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import os
from pathlib import Path
import stat
from uuid import uuid4


def file_identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _verify(stream, digest: str, identity: tuple[int, ...] | None = None) -> None:
    info = os.fstat(stream.fileno())
    if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (identity is not None and (not info.st_ino or file_identity(info) != identity))
            or hashlib.file_digest(stream, "sha256").hexdigest() != digest
            or file_identity(os.fstat(stream.fileno())) != file_identity(info)):
        raise OSError("迁移后的文件已发生变化，保留原件。")


def reject_named_streams(path: Path) -> None:
    """Reject data that cannot be represented by copying or hashing the default stream."""
    if os.name != "nt":
        return
    path_text = os.path.abspath(path)
    if not path_text.startswith("\\\\?\\"):
        path_text = "\\\\?\\UNC\\" + path_text[2:] if path_text.startswith("\\\\") else "\\\\?\\" + path_text
    info = _FindStreamData()
    handle = _find_first_stream(path_text, 0, ctypes.byref(info), 0)
    if handle == wintypes.HANDLE(-1).value:
        error = ctypes.get_last_error()
        # No streams (e.g. an ordinary directory), or a filesystem without stream support.
        if error in (38, 87):
            return
        raise ctypes.WinError(error)
    try:
        while True:
            if info.name != "::$DATA":
                raise OSError(f"资源包含不受支持的 NTFS 命名数据流：{path}")
            if not _find_next_stream(handle, ctypes.byref(info)):
                error = ctypes.get_last_error()
                if error != 38:  # ERROR_HANDLE_EOF
                    raise ctypes.WinError(error)
                return
    finally:
        _find_close(handle)


if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _open = _kernel.CreateFileW
    _open.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                      wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _open.restype = wintypes.HANDLE
    _dispose = _kernel.SetFileInformationByHandle
    _dispose.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    _dispose.restype = wintypes.BOOL
    _close = _kernel.CloseHandle
    _close.argtypes = (wintypes.HANDLE,)
    _close.restype = wintypes.BOOL

    class _FindStreamData(ctypes.Structure):
        _fields_ = (("size", ctypes.c_longlong), ("name", wintypes.WCHAR * 296))

    _find_first_stream = _kernel.FindFirstStreamW
    _find_first_stream.argtypes = (
        wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(_FindStreamData), wintypes.DWORD,
    )
    _find_first_stream.restype = wintypes.HANDLE
    _find_next_stream = _kernel.FindNextStreamW
    _find_next_stream.argtypes = (wintypes.HANDLE, ctypes.POINTER(_FindStreamData))
    _find_next_stream.restype = wintypes.BOOL
    _find_close = _kernel.FindClose
    _find_close.argtypes = (wintypes.HANDLE,)
    _find_close.restype = wintypes.BOOL

    def _locked_reader(path: Path, *, delete_access: bool = False):
        # GENERIC_READ, optional DELETE, FILE_SHARE_READ, OPEN_EXISTING,
        # FILE_FLAG_OPEN_REPARSE_POINT. Keep writers and renames out until close.
        handle = _open(str(path), 0x80000000 | (0x10000 if delete_access else 0), 1,
                       None, 3, 0x00200000, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except OSError:
            _close(handle)
            raise
        return os.fdopen(fd, "rb")


def retire_verified_file(source: Path, committed: Path | None, original: os.stat_result, digest: str) -> None:
    """Only known disposable staging or rejected install bytes may omit a copy."""
    identity = file_identity(original)
    if os.name == "nt":
        reader = _locked_reader(committed) if committed is not None else nullcontext()
        with reader as copy, _locked_reader(source, delete_access=True) as old:
            if copy is not None:
                _verify(copy, digest)
            _verify(old, digest, identity)
            reject_named_streams(source)
            # FileDispositionInfo deletes the opened object, never a replacement by name.
            delete = wintypes.BOOLEAN(1)
            if not _dispose(msvcrt.get_osfhandle(old.fileno()), 4, ctypes.byref(delete), ctypes.sizeof(delete)):
                raise ctypes.WinError(ctypes.get_last_error())
        return

    # POSIX has no unlink-by-file-descriptor. Atomically claim the name before
    # verifying it a final time. Restore a raced replacement without clobbering
    # any newer file at the original name.
    reader = committed.open("rb") if committed is not None else nullcontext()
    with reader as copy, source.open("rb") as old:
        if copy is not None:
            _verify(copy, digest)
        if file_identity(source.lstat()) != identity:
            raise OSError("迁移后的文件已被替换，保留原件。")
        claimed = source.with_name(f".dc-retire-{uuid4().hex}")
        source.rename(claimed)
        try:
            if (file_identity(claimed.lstat()) != identity
                    or (committed is not None
                        and file_identity(committed.lstat()) != file_identity(os.fstat(copy.fileno())))):
                raise OSError("迁移后的文件已发生变化，保留原件。")
            _verify(old, digest, identity)
        except BaseException:
            # If a new source also exists, retain both files.
            os.link(claimed, source, follow_symlinks=False)
            claimed.unlink()
            raise
        claimed.unlink()
