from contextlib import contextmanager
import json
from pathlib import Path
import sys

import pytest


_RELEASE_PETS = json.loads(
    (Path(__file__).resolve().parents[1] / "packaging/bundled-pets.json").read_text(encoding="utf-8")
)


@pytest.fixture(autouse=True)
def isolate_desktop_wallpaper(monkeypatch, tmp_path_factory):
    from shiyi_desktop_pet import wallpaper_service, wallpaper_sync, windows_wallpaper

    def unexpected_native_call(*args, **kwargs):
        pytest.fail("Inject a fake wallpaper backend for this test")

    monkeypatch.setattr(windows_wallpaper.WindowsDesktopWallpaperBackend, "snapshot", unexpected_native_call)
    monkeypatch.setattr(windows_wallpaper.WindowsDesktopWallpaperBackend, "apply", unexpected_native_call)
    monkeypatch.setattr(wallpaper_service, "apply_windows_desktop_wallpaper", unexpected_native_call)
    monkeypatch.setattr(wallpaper_sync, "default_sync_root", lambda: tmp_path_factory.mktemp("wallpaper-sync"))


@pytest.fixture(scope="session")
def release_pet_ids():
    return sorted(_RELEASE_PETS)


@pytest.fixture(scope="session")
def source_pet_ids():
    pets = Path(__file__).resolve().parents[1] / "src/shiyi_desktop_pet/resources/pets"
    return sorted(path.name for path in pets.iterdir() if path.is_dir())


@pytest.fixture(params=_RELEASE_PETS)
def release_pet(request):
    return request.param, _RELEASE_PETS[request.param]


@pytest.fixture
def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


@pytest.fixture
def exclusive_read_lock():
    if sys.platform != "win32":
        pytest.skip("requires Windows file sharing")

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE
    close_handle = kernel.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL

    @contextmanager
    def lock(path: Path):
        read_access, open_existing, normal_attributes = 0x80000000, 3, 0x80
        handle = create_file(
            str(path), read_access, 0, None, open_existing, normal_attributes, None
        )
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            if not close_handle(handle):
                raise ctypes.WinError(ctypes.get_last_error())

    return lock
