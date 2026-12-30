"""Yield the desktop to a static wallpaper without closing Wallpaper Engine.

Only a visible desktop renderer can initiate a hand-off. The recovery record
stores a process identity, never an executable path or a command line.
"""

from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
from dataclasses import dataclass
from pathlib import Path
import subprocess
from time import monotonic, sleep
from typing import Callable
from uuid import UUID


@dataclass(frozen=True, slots=True)
class EngineSession:
    pid: int
    created: int

    @classmethod
    def load(cls, data: dict) -> EngineSession:
        pid, created = data["pid"], data["created"]
        if type(pid) is not int or not 0 < pid < 2**32 or type(created) is not int or not 0 < created < 2**64:
            raise ValueError("Invalid wallpaper renderer identity")
        return cls(pid, created)


def _api(library, name, result, *arguments):
    function = getattr(library, name)
    function.argtypes = arguments
    function.restype = result
    return function


def _process(pid: int) -> tuple[EngineSession, Path] | None:
    kernel = C.WinDLL("kernel32")
    handle = _api(kernel, "OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)(0x1000, False, pid)
    if not handle:
        return None
    try:
        name = C.create_unicode_buffer(32768)
        size = W.DWORD(len(name))
        query = _api(kernel, "QueryFullProcessImageNameW", W.BOOL, W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD))
        if not query(handle, 0, name, C.byref(size)):
            return None
        path = Path(name.value)
        if (not path.is_absolute() or path.name.lower() not in {"wallpaper64.exe", "wallpaper32.exe"}
                or path.parent.name.lower() != "wallpaper_engine"):
            return None
        times = (C.c_uint64 * 4)()
        get_times = _api(kernel, "GetProcessTimes", W.BOOL, W.HANDLE, *([C.c_void_p] * 4))
        if not get_times(handle, *(C.byref(times, n * 8) for n in range(4))):
            return None
        return EngineSession(pid, times[0]), path
    finally:
        _api(kernel, "CloseHandle", W.BOOL, W.HANDLE)(handle)


def visible_session() -> EngineSession | None:
    """Look only below the desktop hosts. Ignore tray processes and pop-out previews."""
    user = C.WinDLL("user32")
    find = _api(user, "FindWindowExW", W.HWND, W.HWND, W.HWND, W.LPCWSTR, W.LPCWSTR)
    visible = _api(user, "IsWindowVisible", W.BOOL, W.HWND)
    get_class = _api(user, "GetClassNameW", C.c_int, W.HWND, W.LPWSTR, C.c_int)
    get_pid = _api(user, "GetWindowThreadProcessId", W.DWORD, W.HWND, C.POINTER(W.DWORD))
    callback = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
    children = _api(user, "EnumChildWindows", W.BOOL, W.HWND, callback, W.LPARAM)
    pids = set()
    name = C.create_unicode_buffer(128)

    @callback
    def visit(hwnd, _):
        if visible(hwnd) and get_class(hwnd, name, len(name)) and name.value.startswith("WPEDesktop"):
            pid = W.DWORD()
            if get_pid(hwnd, C.byref(pid)):
                pids.add(pid.value)
        return True

    for host in ("Progman", "WorkerW"):
        hwnd = None
        while hwnd := find(None, hwnd, host, None):
            if visible(hwnd):
                children(hwnd, visit, 0)
    if not pids:
        return None
    if len(pids) != 1 or (process := _process(pids.pop())) is None:
        raise OSError("Cannot identify a unique Wallpaper Engine renderer")
    return process[0]


class _TrustFile(C.Structure):
    _fields_ = [("size", W.DWORD), ("path", W.LPCWSTR), ("file", W.HANDLE), ("subject", C.c_void_p)]


class _TrustData(C.Structure):
    _fields_ = [
        ("size", W.DWORD), ("policy", C.c_void_p), ("client", C.c_void_p),
        ("ui", W.DWORD), ("revocation", W.DWORD), ("choice", W.DWORD),
        ("file", C.POINTER(_TrustFile)), ("action", W.DWORD), ("state", W.HANDLE),
        ("url", W.LPWSTR), ("flags", W.DWORD), ("context", W.DWORD), ("settings", C.c_void_p),
    ]


class _ProviderCert(C.Structure):
    # Only the first two fields of CRYPT_PROVIDER_CERT are accessed.
    _fields_ = [("size", W.DWORD), ("certificate", C.c_void_p)]


def _signed_engine(path: Path) -> bool:
    """Check Authenticode and the verified leaf's organization locally, with no UI."""
    trust = C.WinDLL("wintrust")
    crypt = C.WinDLL("crypt32")
    action = (C.c_ubyte * 16).from_buffer_copy(UUID("00AAC56B-CD44-11D0-8CC2-00C04FC295EE").bytes_le)
    source = _TrustFile(C.sizeof(_TrustFile), str(path))
    info = _TrustData(size=C.sizeof(_TrustData), ui=2, choice=1, file=C.pointer(source),
                      action=1, flags=0x1000)  # WTD_CACHE_ONLY_URL_RETRIEVAL
    verify = _api(trust, "WinVerifyTrust", W.LONG, W.HWND, C.c_void_p, C.POINTER(_TrustData))
    try:
        if verify(-1, action, C.byref(info)) != 0 or not info.state:
            return False
        data = _api(trust, "WTHelperProvDataFromStateData", C.c_void_p, W.HANDLE)(info.state)
        signer = _api(trust, "WTHelperGetProvSignerFromChain", C.c_void_p, C.c_void_p, W.DWORD, W.BOOL, W.DWORD)
        chain = signer(data, 0, False, 0) if data else None
        get_cert = _api(trust, "WTHelperGetProvCertFromChain", C.POINTER(_ProviderCert), C.c_void_p, W.DWORD)
        leaf = get_cert(chain, 0) if chain else None
        if not leaf or not leaf.contents.certificate:
            return False
        name = C.create_unicode_buffer(128)
        get_name = _api(crypt, "CertGetNameStringW", W.DWORD, C.c_void_p, W.DWORD, W.DWORD,
                        C.c_char_p, W.LPWSTR, W.DWORD)
        # CERT_NAME_ATTR_TYPE, subject organization (O).
        length = get_name(leaf.contents.certificate, 3, 0, b"2.5.4.10", name, len(name))
        return 1 < length < len(name) and name.value == "Skutta Software GmbH"
    finally:
        info.action = 2  # WTD_STATEACTION_CLOSE
        verify(-1, action, C.byref(info))


def _control(session: EngineSession, *, resume: bool, authorized: Callable[[], bool]) -> bool:
    running = _process(session.pid)
    if not running or running[0] != session:
        return False  # Never start a new instance or take over another user's session.
    path = running[1]
    expected = None if resume else session
    if visible_session() != expected:
        return False
    if not _signed_engine(path):
        raise OSError("Wallpaper Engine publisher could not be verified")
    # Verification and the durable recovery write can take time. Recheck
    # both the desktop window and the process just before dispatch.
    if not authorized() or visible_session() != expected or _process(session.pid) != running:
        return False
    try:
        subprocess.run(
            [str(path), "-control", "play" if resume else "stop"], cwd=path.parent,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=3, check=True,
        )
    except subprocess.SubprocessError as error:
        raise OSError("Wallpaper Engine control failed") from error
    return True


def yield_desktop(session: EngineSession, authorized: Callable[[], bool]) -> bool:
    # A successful CLI exit can leave the renderer up during a Windows
    # wallpaper change. Only retry while the same desktop is still covered.
    for attempt, wait in enumerate((0.5, 1.0)):
        if not _control(session, resume=False, authorized=authorized):
            if not attempt:
                return False
            if visible_session() is None:
                return True
            break
        deadline = monotonic() + wait
        while True:
            current = visible_session()
            if current is None:
                return True
            if current != session:
                raise OSError("Wallpaper Engine renderer changed")
            if monotonic() >= deadline:
                break
            sleep(0.04)
    raise OSError("Wallpaper Engine still covers the desktop")


def resume(session: EngineSession) -> None:
    _control(session, resume=True, authorized=lambda: True)
