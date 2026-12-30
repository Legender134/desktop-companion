"""Read and set recoverable, static Windows desktop wallpapers."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
from pathlib import Path
import sys
from threading import local, Thread
from time import monotonic
from typing import Protocol
from uuid import UUID


class WallpaperUnsupportedError(RuntimeError):
    """Windows confirmed a user-selected background mode outside static pictures."""


class WallpaperUnavailableError(OSError):
    """Windows could not establish the current desktop state."""


class WallpaperChangedError(WallpaperUnavailableError):
    """Windows reported a different desktop state just before a write."""


@dataclass(frozen=True, slots=True)
class WallpaperSnapshot:
    path: Path
    style: str
    tile: str
    registry_path: Path | None = None
    spi_path: Path | None = None

    def same_picture_and_layout(self, other: WallpaperSnapshot) -> bool:
        return (
            _normalized_path(self.path) == _normalized_path(other.path)
            and self.style == other.style and self.tile == other.tile
        )


class DesktopWallpaperBackend(Protocol):
    def snapshot(self) -> WallpaperSnapshot: ...

    def apply(self, snapshot: WallpaperSnapshot, *, expected: WallpaperSnapshot) -> None: ...


_DESKTOP_KEY = r"Control Panel\Desktop"
_WALLPAPERS_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Wallpapers"
_SPOTLIGHT_KEY = r"Software\Microsoft\Windows\CurrentVersion\DesktopSpotlight\Settings"
_SPI_GETDESKWALLPAPER = 0x0073
_SPI_SETDESKWALLPAPER = 0x0014
_SPIF_UPDATEINIFILE = 0x01
_SPIF_SENDCHANGE = 0x02
_PM_QS_SENDMESSAGE = 0x00400000
_DESKTOP_WALLPAPER_CLASS = UUID("C2CF3110-460E-4FC1-B9D0-8A1C0C9CC4BD")
_DESKTOP_WALLPAPER_INTERFACE = UUID("B92B56A9-8B55-4E14-9A89-0199BBB6F93B")
_RPC_E_CHANGED_MODE = -2147417850
_CLSCTX_LOCAL_SERVER = 0x04
_LAYOUTS = {("0", "0"): 0, ("0", "1"): 1, ("2", "0"): 2,
            ("6", "0"): 3, ("10", "0"): 4, ("22", "0"): 5}
_APARTMENT = local()


@contextmanager
def desktop_wallpaper_apartment() -> Iterator[None]:
    """Own a COM apartment for the lifetime of the wallpaper worker."""
    if sys.platform != "win32" or getattr(_APARTMENT, "ole32", None) is not None:
        yield
        return
    ole32 = ctypes.WinDLL("ole32")
    initialize = ole32.CoInitializeEx
    initialize.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    initialize.restype = ctypes.c_long
    uninitialize = ole32.CoUninitialize
    uninitialize.argtypes = []
    uninitialize.restype = None
    status = initialize(None, 0x02)  # COINIT_APARTMENTTHREADED
    if status < 0 and status != _RPC_E_CHANGED_MODE:
        raise WallpaperUnavailableError("Could not initialize the Windows wallpaper interface")
    _APARTMENT.ole32 = ole32
    try:
        yield
    finally:
        del _APARTMENT.ole32
        if status >= 0:
            uninitialize()


def wait_for_wallpaper_worker(worker: Thread, timeout: float) -> bool:
    """Allow synchronous Windows notifications to finish during UI teardown."""
    if sys.platform != "win32" or timeout <= 0 or not worker.is_alive():
        worker.join(timeout=max(0.0, timeout))
        return not worker.is_alive()

    # SPI_SETDESKWALLPAPER with SPIF_SENDCHANGE can wait for our own windows
    # even after Qt's event loop has exited. Service sent messages only. Do
    # not remove posted work or re-enter the Qt event loop during shutdown.
    deadline = monotonic() + timeout
    peek = ctypes.WinDLL("user32").PeekMessageW
    peek.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
    peek.restype = wintypes.BOOL
    message = wintypes.MSG()
    while worker.is_alive() and monotonic() < deadline:
        peek(ctypes.byref(message), None, 0, 0, _PM_QS_SENDMESSAGE)
        worker.join(timeout=max(0.0, min(0.015, deadline - monotonic())))
    return not worker.is_alive()


def _spi(action: int, size: int, value, flags: int = 0) -> None:
    call = ctypes.WinDLL("user32", use_last_error=True).SystemParametersInfoW
    call.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
    call.restype = wintypes.BOOL
    if not call(action, size, value, flags):
        raise ctypes.WinError(ctypes.get_last_error())


def _desktop_wallpaper() -> tuple[str, int]:
    """Query the shell for the common source image and wallpaper position."""
    with desktop_wallpaper_apartment():
        return _query_desktop_wallpaper(_APARTMENT.ole32)


def _query_desktop_wallpaper(ole32) -> tuple[str, int]:
    instance = ctypes.c_void_p()
    clsid = (ctypes.c_ubyte * 16).from_buffer_copy(_DESKTOP_WALLPAPER_CLASS.bytes_le)
    iid = (ctypes.c_ubyte * 16).from_buffer_copy(_DESKTOP_WALLPAPER_INTERFACE.bytes_le)
    create = ole32.CoCreateInstance
    create.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                       ctypes.POINTER(ctypes.c_void_p)]
    create.restype = ctypes.c_long
    if create(ctypes.byref(clsid), None, _CLSCTX_LOCAL_SERVER, ctypes.byref(iid), ctypes.byref(instance)) < 0 or not instance:
        raise OSError("Could not open the Windows desktop wallpaper interface")
    vtable = ctypes.cast(instance, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    release = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vtable[2])
    value = ctypes.c_void_p()
    try:
        get_wallpaper = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)
        )(vtable[4])
        read_int = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))
        get_position = read_int(vtable[11])
        get_status = read_int(vtable[17])
        free = ole32.CoTaskMemFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = None
        slideshow = ctypes.c_int()
        if get_status(instance, ctypes.byref(slideshow)) < 0:
            raise OSError("Could not query the Windows desktop slideshow status")
        if slideshow.value & 0x04:  # DSS_DISABLED_BY_REMOTE_SESSION
            raise WallpaperUnavailableError("Windows desktop wallpaper is unavailable in this session")
        if slideshow.value & 0x02:  # DSS_SLIDESHOW
            raise WallpaperUnsupportedError("Windows desktop wallpaper is a slideshow")
        result = get_wallpaper(instance, None, ctypes.byref(value))
        if result < 0:
            raise OSError("Could not query the Windows desktop wallpaper")
        if result != 0 or not value:
            # The shell does not always return a common source for static or solid backgrounds.
            return "", -1
        position = ctypes.c_int()
        if get_position(instance, ctypes.byref(position)) < 0:
            raise OSError("Could not query the Windows desktop wallpaper position")
        return ctypes.wstring_at(value), position.value
    finally:
        if value:
            free(value)
        release(instance)


def _normalized_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _windows_cache_path(path: Path) -> bool:
    roaming = os.environ.get("APPDATA")
    if not roaming:
        return False
    cache = Path(roaming) / "Microsoft" / "Windows" / "Themes"
    return _normalized_path(path) == _normalized_path(cache / "TranscodedWallpaper")


class WindowsDesktopWallpaperBackend:
    """Only write when a recoverable static picture and its layout are known."""

    @staticmethod
    def _check_background_mode() -> None:
        """Reject remote, ambiguous and non-picture sessions before shell COM."""
        if sys.platform != "win32":
            raise WallpaperUnavailableError("Wallpaper sync requires Windows")
        import winreg

        def optional_dword(key_path: str, name: str) -> int | None:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                    value, kind = winreg.QueryValueEx(key, name)
            except FileNotFoundError:
                return None
            if kind != winreg.REG_DWORD:
                raise WallpaperUnavailableError("Unrecognized Windows background type")
            return value

        # A remote session can suppress or obscure the active background.
        if ctypes.WinDLL("user32").GetSystemMetrics(0x1000):  # SM_REMOTESESSION
            raise WallpaperUnavailableError("Windows wallpaper is unavailable in a remote session")
        background = optional_dword(_WALLPAPERS_KEY, "BackgroundType")
        spotlight = optional_dword(_SPOTLIGHT_KEY, "EnabledState")
        if background in (1, 2, 3):  # Solid color, slideshow, Spotlight
            raise WallpaperUnsupportedError("Windows background mode is not a static picture")
        if spotlight not in (None, 0) or background not in (None, 0):
            raise WallpaperUnavailableError("Windows background type is ambiguous")
        # Windows 11 can omit BackgroundType for a static picture. With
        # Spotlight explicitly off we can still verify the shared picture,
        # slideshow status and layout against the shell, SPI and registry.
        if background is None and spotlight is None and sys.getwindowsversion().build >= 22000:
            raise WallpaperUnavailableError("Windows background mode could not be confirmed")

    def snapshot(self) -> WallpaperSnapshot:
        self._check_background_mode()
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _DESKTOP_KEY) as key:
            try:
                registry, path_type = winreg.QueryValueEx(key, "Wallpaper")
                style, style_type = winreg.QueryValueEx(key, "WallpaperStyle")
                tile, tile_type = winreg.QueryValueEx(key, "TileWallpaper")
            except FileNotFoundError as error:
                raise WallpaperUnavailableError("Windows wallpaper layout could not be confirmed") from error
        if path_type == winreg.REG_EXPAND_SZ:
            registry = winreg.ExpandEnvironmentStrings(registry)
        elif path_type != winreg.REG_SZ:
            raise WallpaperUnavailableError("Unrecognized Windows wallpaper path")
        if style_type != winreg.REG_SZ or tile_type != winreg.REG_SZ:
            raise WallpaperUnavailableError("Unrecognized Windows wallpaper layout")

        spi_buffer = ctypes.create_unicode_buffer(32768)
        _spi(_SPI_GETDESKWALLPAPER, len(spi_buffer), spi_buffer)
        if not registry or not spi_buffer.value or (style, tile) not in _LAYOUTS:
            raise WallpaperUnavailableError("Windows wallpaper path or layout could not be confirmed")
        # Opening the desktop COM server is expensive in unsupported sessions.
        # Only do it once the local policy and layout checks have succeeded.
        shell, position = _desktop_wallpaper()
        if not all((shell, registry, spi_buffer.value)) or _LAYOUTS.get((style, tile)) != position:
            raise WallpaperUnavailableError("Windows wallpaper path or layout could not be confirmed")
        path, registry_path, spi_path = map(Path, (shell, registry, spi_buffer.value))
        if not all(item.is_absolute() for item in (path, registry_path, spi_path)):
            raise WallpaperUnavailableError("Windows wallpaper path is not absolute")
        for item in (registry_path, spi_path):
            if _normalized_path(item) != _normalized_path(path) and not _windows_cache_path(item):
                raise WallpaperUnavailableError("Windows wallpaper sources disagree")
        if _windows_cache_path(path):
            raise WallpaperUnavailableError("Windows did not identify the original wallpaper source")
        return WallpaperSnapshot(path, style, tile, registry_path, spi_path)

    def apply(self, snapshot: WallpaperSnapshot, *, expected: WallpaperSnapshot) -> None:
        self.apply_authorized(snapshot, expected=expected, authorized=lambda: True)

    def apply_authorized(
        self, snapshot: WallpaperSnapshot, *, expected: WallpaperSnapshot, authorized: Callable[[], bool],
    ) -> bool:
        if not snapshot.path.is_absolute() or not snapshot.path.is_file():
            raise OSError("Windows wallpaper source is unavailable")
        current = self.snapshot()
        if not expected.same_picture_and_layout(current):
            raise WallpaperChangedError("Windows wallpaper changed before application")
        if (current.style, current.tile) != (snapshot.style, snapshot.tile):
            raise WallpaperChangedError("Windows wallpaper layout changed before application")
        if not authorized():
            return False
        # Preserve the confirmed style/tile values. SPI changes only the picture.
        _spi(
            _SPI_SETDESKWALLPAPER, 0, ctypes.c_wchar_p(str(snapshot.path)),
            _SPIF_UPDATEINIFILE | _SPIF_SENDCHANGE,
        )
        return True
