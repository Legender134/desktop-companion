"""Desktop ownership with a simulated Wallpaper Engine. No real desktop writes."""

from dataclasses import replace
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

from shiyi_desktop_pet import _wallpaper_engine as engine
from shiyi_desktop_pet.windows_wallpaper import WallpaperSnapshot
from test_wallpaper_sync import journal, picture, shutdown, sync, verified


class Renderer:
    session = engine.EngineSession(51, 1024)

    def __init__(self):
        self.active = True
        self.calls = []

    def visible_session(self):
        return self.session if self.active else None

    def yield_desktop(self, session, authorized):
        assert session == self.session
        if not authorized():
            return False
        self.calls.append("stop")
        self.active = False
        return True

    def resume(self, session):
        assert session == self.session
        self.calls.append("play")
        self.active = True


@pytest.mark.parametrize("restore", ["exit", "disable", "restart", "button"])
def test_follow_two_forms_and_restore_only_our_render_session(sync, qtbot, tmp_path, restore):
    desktop, root, original, controller = sync
    renderer = Renderer()
    images = {"first": picture(tmp_path / "a.png", 0xFFAB1245), "next": picture(tmp_path / "b.png", 0xFF558877)}
    owner = controller(user_wallpaper=lambda pet, form: images.get(form))
    owner._worker._transaction.engine = renderer
    owner.set_options(True, "main", restore == "exit")
    owner.on_context_committed("main", "pet", "first", 1)
    qtbot.waitUntil(lambda: "Wallpaper Engine" in owner.message)
    assert desktop.current.path.read_bytes() == images["first"].read_bytes()
    assert journal(root)["original"]["engine"] == {"pid": 51, "created": 1024}
    owner.on_context_committed("main", "pet", "next", 1)
    qtbot.waitUntil(lambda: owner.message == "已更新桌面壁纸。")
    assert renderer.calls == ["stop"]
    assert desktop.current.path.read_bytes() == images["next"].read_bytes()
    if restore == "exit":
        shutdown(owner)
    else:
        if restore == "restart":
            shutdown(owner)
            owner = controller()
            owner._worker._transaction.engine = renderer
        if restore == "button":
            owner.restore()
        else:
            owner.set_options(False, "main", False)
        qtbot.waitUntil(lambda: renderer.active)
        shutdown(owner)
    assert journal(root)["state"] == "idle"
    assert desktop.current.path == original
    assert renderer.calls == ["stop", "play"]


def test_manual_selection_stays_until_explicit_restore(sync, tmp_path, qtbot):
    desktop, root, original, controller = sync
    renderer = Renderer()
    owner = controller()
    owner._worker._transaction.engine = renderer
    owner.set_options(True, "main", True)
    for n, color in enumerate([0xFFAB1245, 0xFF005522], 1):
        path = picture(tmp_path / f"pic{n}.png", color)
        assert owner.set_manual_wallpaper(path, verified(path).sha256)
        qtbot.waitUntil(lambda: owner._manual_work is None)
        assert desktop.current.path.read_bytes() == path.read_bytes()
    assert renderer.calls == ["stop"] and journal(root)["state"] == "released"
    shutdown(owner)
    assert not renderer.active and desktop.current.path.read_bytes() == path.read_bytes()
    owner = controller()
    owner._worker._transaction.engine = renderer
    owner.set_options(True, "main", True)
    owner.restore()
    qtbot.waitUntil(lambda: owner.message == "已恢复原桌面壁纸。")
    assert renderer.calls == ["stop", "play"] and desktop.current.path == original


@pytest.mark.parametrize("follow_again", [False, True])
def test_restore_manual_picture_after_restart_with_follow_off(sync, tmp_path, qtbot, follow_again):
    desktop, root, original, controller = sync
    renderer = Renderer()
    chosen = picture(tmp_path / "selected.png", 0xFFAE1281)
    owner = controller()
    owner._worker._transaction.engine = renderer
    owner.set_options(False, "main", True)
    assert owner.set_manual_wallpaper(chosen, verified(chosen).sha256)
    qtbot.waitUntil(lambda: owner._manual_work is None)
    shutdown(owner)
    assert desktop.current.path.read_bytes() == chosen.read_bytes()
    assert renderer.calls == ["stop"]
    assert journal(root)["state"] == "released"

    next_image = picture(tmp_path / "next.png", 0xFFAE1FB1)
    owner = controller(user_wallpaper=lambda *_: next_image)
    owner._worker._transaction.engine = renderer
    owner.set_options(False, "main", True)
    if follow_again:
        owner.on_context_committed("main", "pet", "next", 2)
        owner.set_options(True, "main", True)
        qtbot.waitUntil(lambda: owner.message == "已更新桌面壁纸。")
        assert desktop.current.path.read_bytes() == next_image.read_bytes()
        assert renderer.calls == ["stop"]
        owner.set_options(False, "main", True)
    else:
        owner.restore()
    qtbot.waitUntil(lambda: owner.message == "已恢复原桌面壁纸。")
    assert desktop.current.path == original and renderer.calls == ["stop", "play"]
    assert journal(root)["state"] == "idle"


@pytest.mark.parametrize("change", ["renderer", "static", "failed_write", "control_failed"])
def test_renderer_never_takes_over_a_changed_desktop(sync, qtbot, tmp_path, change):
    desktop, _, original, controller = sync
    renderer = Renderer()
    path = picture(tmp_path / "pet.png", 0xFF123456)
    manual = picture(tmp_path / "user.png", 0xFFABC312)
    owner = controller(user_wallpaper=lambda *_: path)
    owner._worker._transaction.engine = renderer
    if change == "failed_write":
        desktop.fail_before_write = True
    if change == "control_failed":
        renderer.yield_desktop = Mock(side_effect=OSError("unverified publisher"))
    owner.set_options(True, "main", True)
    owner.on_context_committed("main", "pet", "first", 1)
    qtbot.waitUntil(lambda: bool(owner.message))
    if change == "failed_write":
        assert "失败" in owner.message and not renderer.calls
    elif change == "control_failed":
        assert "仍可能遮住" in owner.message
    elif change == "renderer":
        renderer.active = True
        owner.on_context_committed("main", "pet", "next", 1)
        qtbot.waitUntil(lambda: "保留手动" in owner.message)
    else:
        desktop.current = WallpaperSnapshot(manual, "10", "0")
    shutdown(owner)
    if change in {"renderer", "static"}:
        assert renderer.calls == ["stop"]
        assert desktop.current.path.read_bytes() == (manual if change == "static" else path).read_bytes()
    else:
        assert desktop.current.path == original
        assert renderer.calls == []


@pytest.mark.parametrize("reason", ["recycled", "hidden", "revoked", "unsigned", "changed", "valid"])
def test_control_requires_the_visible_signed_owner_and_current_request(monkeypatch, reason):
    owner = engine.EngineSession(7, 1234)
    path = Path("wallpaper_engine/wallpaper64.exe")
    identity = (owner, path)
    newer = (replace(owner, created=4321), path)
    calls = iter([newer if reason == "recycled" else identity, newer if reason == "changed" else identity])
    monkeypatch.setattr(engine, "_process", lambda pid: next(calls))
    monkeypatch.setattr(engine, "_signed_engine", lambda _: reason != "unsigned")
    monkeypatch.setattr(engine, "visible_session", lambda: None if reason == "hidden" else owner)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    if reason == "unsigned":
        with pytest.raises(OSError):
            engine._control(owner, resume=False, authorized=lambda: True)
    else:
        assert engine._control(owner, resume=False, authorized=lambda: reason != "revoked") == (reason == "valid")
    if reason == "valid":
        assert run.call_args.args[0] == [str(path), "-control", "stop"]
        assert run.call_args.kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW
    else:
        run.assert_not_called()


@pytest.mark.parametrize("response", ["immediate", "delayed", "busy", "revoked", "other"])
def test_stop_observes_the_renderer_and_rechecks_permission_before_one_retry(monkeypatch, response):
    session = engine.EngineSession(77, 3000)
    clock = [0.0]
    commands = []

    def execute(current, *, resume, authorized):
        assert current == session and not resume
        if not authorized():
            return False
        commands.append(clock[0])
        return True

    def visible():
        if response == "other":
            return replace(session, created=3001)
        if response == "immediate" or (response == "delayed" and len(commands) == 2):
            return None
        return session

    monkeypatch.setattr(engine, "_control", execute)
    monkeypatch.setattr(engine, "visible_session", visible)
    monkeypatch.setattr(engine, "monotonic", lambda: clock[0])
    monkeypatch.setattr(engine, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))

    def allowed():
        return not commands or response != "revoked"

    if response in ("immediate", "delayed"):
        assert engine.yield_desktop(session, allowed)
    else:
        with pytest.raises(OSError):
            engine.yield_desktop(session, allowed)
    assert len(commands) == (2 if response in ("delayed", "busy") else 1)
    assert clock[0] < 2.0


def test_unconfirmed_stop_does_not_block_the_next_form(sync, qtbot, tmp_path):
    desktop, root, original, controller = sync
    renderer = Renderer()
    images = {"a": picture(tmp_path / "a.png", 0xFF101040), "b": picture(tmp_path / "b.png", 0xFF498731)}
    owner = controller(user_wallpaper=lambda pet, form: images.get(form))
    owner._worker._transaction.engine = renderer

    def still_visible(session, authorized):
        assert session == renderer.session and authorized()
        raise OSError("still visible")

    renderer.yield_desktop = still_visible
    owner.set_options(True, "main", True)
    owner.on_context_committed("main", "pet", "a", 1)
    qtbot.waitUntil(lambda: "仍可能遮住" in owner.message)
    assert journal(root)["original"]["engine"] is None
    del renderer.yield_desktop
    owner.on_context_committed("main", "pet", "b", 1)
    qtbot.waitUntil(lambda: not renderer.active)
    assert desktop.current.path.read_bytes() == images["b"].read_bytes()
    shutdown(owner)
    assert renderer.calls == ["stop", "play"] and desktop.current.path == original


def test_resume_ignores_restarted_or_visible_players(monkeypatch):
    owner = engine.EngineSession(7, 1234)
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(engine, "_signed_engine", lambda _: True)
    for process in [None, (replace(owner, created=4321), Path("x")), (owner, Path("x"))]:
        monkeypatch.setattr(engine, "_process", lambda pid: process)
        monkeypatch.setattr(engine, "visible_session", lambda: owner)
        engine.resume(owner)
    run.assert_not_called()


def test_invalid_renderer_identity_in_recovery_data_is_rejected():
    for data in ({"pid": -1, "created": 67}, {"pid": True, "created": 32}, {"pid": 3, "created": "exe"}):
        with pytest.raises(ValueError):
            engine.EngineSession.load(data)
