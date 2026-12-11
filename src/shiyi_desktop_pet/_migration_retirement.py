"""Retire an individual source file only while its verified copy is available."""

from __future__ import annotations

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


def retire_verified_file(source: Path, committed: Path, original: os.stat_result, digest: str) -> None:
    identity = file_identity(original)
    if os.name == "nt":
        with _locked_reader(committed) as copy, _locked_reader(source, delete_access=True) as old:
            _verify(copy, digest)
            _verify(old, digest, identity)
            # FileDispositionInfo deletes the opened object, never a replacement by name.
            delete = wintypes.BOOLEAN(1)
            if not _dispose(msvcrt.get_osfhandle(old.fileno()), 4, ctypes.byref(delete), ctypes.sizeof(delete)):
                raise ctypes.WinError(ctypes.get_last_error())
        return

    # POSIX has no unlink-by-file-descriptor. Atomically claim the name before
    # verifying it a final time. Restore a raced replacement without clobbering
    # any newer file at the original name.
    with committed.open("rb") as copy, source.open("rb") as old:
        _verify(copy, digest)
        if file_identity(source.lstat()) != identity:
            raise OSError("迁移后的文件已被替换，保留原件。")
        claimed = source.with_name(f".dc-retire-{uuid4().hex}")
        source.rename(claimed)
        try:
            if (file_identity(claimed.lstat()) != identity
                    or file_identity(committed.lstat()) != file_identity(os.fstat(copy.fileno()))):
                raise OSError("迁移后的文件已发生变化，保留原件。")
            _verify(old, digest, identity)
        except BaseException:
            # If a new source also exists, retain both files.
            os.link(claimed, source, follow_symlinks=False)
            claimed.unlink()
            raise
        claimed.unlink()
