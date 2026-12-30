"""Preserve aggregate atlas limits and wallpaper recovery across pacing optimizations."""

import logging
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from shiyi_desktop_pet import _animation_atlas as atlas
from shiyi_desktop_pet import windows_wallpaper
from shiyi_desktop_pet.addon_pack import apply_addon_pack
from shiyi_desktop_pet.windows_wallpaper import WallpaperUnavailableError
from test_stage3a_catalog_geometry import wide_pack
from test_wallpaper_sync import picture, sync, verified


@pytest.mark.skipif(sys.platform != "win32", reason="Windows session and desktop registry")
@pytest.mark.parametrize("remote", [True, False])
def test_remote_or_unknown_win11_background_never_opens_shell_com(monkeypatch, remote):
    import winreg

    shell = Mock(side_effect=AssertionError("must not start COM"))
    registry = Mock(side_effect=FileNotFoundError())
    user32 = SimpleNamespace(GetSystemMetrics=lambda flag: remote and flag == 0x1000)
    monkeypatch.setattr(windows_wallpaper, "_desktop_wallpaper", shell)
    monkeypatch.setattr(windows_wallpaper, "ctypes", SimpleNamespace(WinDLL=lambda name: user32))
    monkeypatch.setattr(windows_wallpaper, "sys", SimpleNamespace(
        platform="win32", getwindowsversion=lambda: SimpleNamespace(build=22000)
    ))
    monkeypatch.setattr(winreg, "OpenKey", registry)
    with pytest.raises(WallpaperUnavailableError):
        windows_wallpaper.WindowsDesktopWallpaperBackend._check_background_mode()
    shell.assert_not_called()
    assert registry.call_count == (0 if remote else 2)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop registry")
@pytest.mark.parametrize("background, spotlight, error", [
    (None, 0, None),  # Windows 11 static picture without an explicit BackgroundType.
    (0, None, None),
    (None, 1, WallpaperUnavailableError),
    (0, 1, WallpaperUnavailableError),
    (9, 0, WallpaperUnavailableError),
    (1, 0, windows_wallpaper.WallpaperUnsupportedError),
    (2, 0, windows_wallpaper.WallpaperUnsupportedError),
    (3, 0, windows_wallpaper.WallpaperUnsupportedError),
])
def test_static_picture_can_be_confirmed_when_spotlight_is_off(monkeypatch, background, spotlight, error):
    from contextlib import nullcontext
    import winreg

    values = {
        (windows_wallpaper._WALLPAPERS_KEY, "BackgroundType"): background,
        (windows_wallpaper._SPOTLIGHT_KEY, "EnabledState"): spotlight,
    }

    def query(key, name):
        value = values[key, name]
        if value is None:
            raise FileNotFoundError
        return value, winreg.REG_DWORD

    user32 = SimpleNamespace(GetSystemMetrics=lambda _: 0)
    monkeypatch.setattr(windows_wallpaper, "ctypes", SimpleNamespace(WinDLL=lambda _: user32))
    monkeypatch.setattr(windows_wallpaper, "sys", SimpleNamespace(
        platform="win32", getwindowsversion=lambda: SimpleNamespace(build=26300),
    ))
    monkeypatch.setattr(winreg, "OpenKey", lambda root, key: nullcontext(key))
    monkeypatch.setattr(winreg, "QueryValueEx", query)
    with pytest.raises(error) if error else nullcontext():
        windows_wallpaper.WindowsDesktopWallpaperBackend._check_background_mode()


def test_addon_reuses_only_unchanged_base_headers_and_checks_merged_limits(wide_pack, monkeypatch):
    base, addon, _ = wide_pack
    icon = base.icon_atlas or base.atlases[0].key
    inspection = atlas._inspect_atlases(base, icon)
    merged = apply_addon_pack(base, addon)
    reference = atlas._inspect_atlases(merged, icon)
    header = Mock(wraps=atlas._inspect_webp_header)
    monkeypatch.setattr(atlas, "_inspect_webp_header", header)
    candidate = atlas._inspect_atlases(merged, icon, previous=(base, inspection))
    assert candidate == reference
    assert header.call_count == 3
    assert all(call.args[0].parent == addon for call in header.call_args_list)
    with monkeypatch.context() as patch:
        patch.setattr(atlas, "_MAX_ATLAS_BYTES", sum(reference.encoded_bytes.values()) - 1)
        with pytest.raises(ValueError, match="encoded atlas files"):
            atlas._inspect_atlases(merged, icon, previous=(base, inspection))
    with monkeypatch.context() as patch:
        total = sum(w * h for w, h in reference.dimensions.values())
        patch.setattr(atlas, "_MAX_DECODED_PIXELS", total - 1)
        with pytest.raises(ValueError, match="decoded pixels"):
            atlas._inspect_atlases(merged, icon, previous=(base, inspection))
    header.reset_mock()
    monkeypatch.setattr(type(inspection.revision), "sources_match", lambda _: False)
    atlas._inspect_atlases(merged, icon, previous=(base, inspection))
    assert any(call.args[0] in inspection.encoded_bytes for call in header.call_args_list)


@pytest.mark.parametrize("retry", ["explicit", "environment", "manual", "settings"])
def test_wallpaper_auto_failures_back_off_but_new_consent_retries_immediately(
    sync, tmp_path, qtbot, caplog, retry,
):
    desktop, state_root, _, controller = sync
    desktop.snapshot_error = WallpaperUnavailableError("background unavailable")
    candidate = picture(tmp_path / "candidate.png", 0xFF113355)
    syncer = controller(user_wallpaper=lambda *_: candidate)
    caplog.set_level(logging.WARNING, logger="shiyi_desktop_pet.wallpaper_sync")
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: syncer._retry_step == 1)
    assert syncer._timer.interval() == 30_000
    syncer.on_context_committed("owner", "pet", "alt", 1)
    assert syncer._timer.remainingTime() > 25_000
    assert desktop.snapshots == 1 and not state_root.exists()
    for count, delay in enumerate((120, 600, 600), 2):
        # Simulate expiry of only the current timer, keeping log time fixed.
        syncer._timer.stop()
        syncer._retry_at = 0.0
        syncer._resolve()
        qtbot.waitUntil(lambda: syncer._timer.isActive() and desktop.snapshots == count)
        assert syncer._timer.interval() == delay * 1000
    assert caplog.text.count("Wallpaper sync operation failed") == 1
    assert not desktop.writes and not state_root.exists()
    desktop.snapshot_error = None
    if retry == "explicit":
        syncer.refresh()
    elif retry == "environment":
        syncer.environment_changed()
    elif retry == "settings":
        syncer.set_options(True, "owner", True)
    else:
        assert syncer.set_manual_wallpaper(candidate, verified(candidate).sha256)
    qtbot.waitUntil(lambda: len(desktop.writes) == 1)
    assert not syncer._retry_step
