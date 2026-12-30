"""Exercise wallpaper sync without accessing the host's real wallpaper."""

from __future__ import annotations

from dataclasses import replace
import errno
import hashlib
import json
from pathlib import Path
import sys
import threading

from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtGui import QImage
import pytest

from shiyi_desktop_pet import wallpaper_sync, windows_wallpaper
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.pet_window import PetWindow
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.wallpaper_service import VerifiedWallpaper
from shiyi_desktop_pet.wallpaper_sync import WallpaperSyncController
from shiyi_desktop_pet.windows_wallpaper import (
    WallpaperSnapshot, WallpaperUnavailableError, WallpaperUnsupportedError,
)

from app_support import _controller, _StaticPetRegistry


@pytest.mark.parametrize("outcome", ["draw", "hide", "replace", "generation", "playback_token"])
def test_songyu_commits_form_after_its_raster_frame_is_drawn(qapp, qtbot, outcome):
    pets = resource_root() / "pets"
    songyu = PetRegistry._load_definition(pets / "songyu", is_bundled=False)
    shiyi = PetRegistry._load_definition(pets / "shiyi", is_bundled=True)
    app, *_ = _controller(
        qapp,
        settings=AppSettings(
            pet_id="songyu", form_switch_mode="instant", sound_enabled=False, voice_enabled=False,
            gaze_enabled=False, wander_enabled=False, autonomous_actions_enabled=False,
        ),
        pet_registry=_StaticPetRegistry(songyu, shiyi),
        window_factory=lambda catalog: PetWindow(catalog, enable_dcomp=False),
    )
    pet = app.primary_instance
    window = pet.window
    paint_events = []
    commits = []

    class PaintObserver(QObject):
        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.Paint:
                paint_events.append((window.current_frame.action_identity[1], pet.committed_context))
            return False

    observer = PaintObserver(window)
    window.installEventFilter(observer)
    try:
        app.start()
        original = ("songyu", "default", pet.generation)
        qtbot.waitUntil(lambda: pet.committed_context == original)
        pet.contextCommitted.connect(lambda *args: commits.append(args[1:]))
        previous_record = app.settings.instances[pet.instance_id]
        original_size = window.size()
        paint_events.clear()

        app.dispatch_menu(MenuCommand("form", "bell"))
        pet.animation_timer.stop()
        assert pet.stable_form_id == "bell" and window.current_frame.action_identity[1] == "bellIdle"
        assert window.size() == original_size
        assert not paint_events and not commits
        assert app.settings.instances[pet.instance_id] == previous_record
        assert pet.committed_context == original and pet._wallpaper_form == "default"

        if outcome == "draw":
            expected = ("songyu", "bell", pet.generation)
            qtbot.waitUntil(lambda: pet.committed_context == expected)
            assert paint_events[0] == ("bellIdle", original)
            assert commits == [expected]
            assert app.settings.instances[pet.instance_id].form_id == pet._wallpaper_form == "bell"
            assert not app._wallpaper_context_is_current(pet.instance_id, *original)
        else:
            if outcome == "hide":
                window.hide()
            elif outcome == "replace":
                app.dispatch_menu(MenuCommand("form", "default"))
                pet.animation_timer.stop()
            elif outcome == "generation":
                pet.bump_generation()
            else:
                pet._cancel_playback_preload(resume_pacing=False)
            qapp.processEvents()
            assert pet.committed_context == original and pet._wallpaper_form == "default"
            assert app.settings.instances[pet.instance_id] == previous_record
            assert not commits
            if outcome in {"hide", "replace"}:
                assert all(action != "bellIdle" for action, _ in paint_events)
            else:
                assert paint_events[0] == ("bellIdle", original)
            if outcome == "hide":
                window.show()
                expected = ("songyu", "bell", pet.generation)
                qtbot.waitUntil(lambda: pet.committed_context == expected)
                assert paint_events[0] == ("bellIdle", original)
                assert commits == [expected]
    finally:
        app.shutdown()


class FakeDesktop:
    def __init__(self, original: Path) -> None:
        self.current = WallpaperSnapshot(original, "10", "0", original, original)
        self.writes: list[WallpaperSnapshot] = []
        self.snapshots = 0
        self.snapshot_error: Exception | None = None
        self.fail_before_write = False
        self.fail_after_write = False

    def snapshot(self) -> WallpaperSnapshot:
        self.snapshots += 1
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return self.current

    def apply(self, snapshot: WallpaperSnapshot, *, expected: WallpaperSnapshot) -> None:
        assert self.current.same_picture_and_layout(expected)
        if self.fail_before_write:
            raise OSError("fake failure before native write")
        self.writes.append(snapshot)
        self.current = snapshot
        if self.fail_after_write:
            raise OSError("fake interruption after native write")


def picture(path: Path, color: int = 0xFF99AACC, *, format: str = "PNG") -> Path:
    image = QImage(10, 10, QImage.Format.Format_ARGB32)
    image.fill(color)
    assert image.save(str(path), format)
    return path


def journal(state_root: Path) -> dict:
    return json.loads((state_root / "journal.json").read_text(encoding="utf-8"))


def verified(path: Path) -> VerifiedWallpaper:
    return VerifiedWallpaper(path, hashlib.sha256(path.read_bytes()).hexdigest())


def wait_state(qtbot, state_root: Path, state: str) -> None:
    def published() -> bool:
        try:
            return journal(state_root)["state"] == state
        except FileNotFoundError:
            return False
        except PermissionError as error:
            # A Windows atomic rename can also briefly deny the polling reader.
            if (
                sys.platform == "win32" and error.errno == errno.EACCES
                and getattr(error, "winerror", None) in {None, 5, 32, 33}
            ):
                return False
            raise

    qtbot.waitUntil(published)


def shutdown(controller) -> None:
    controller.shutdown()
    assert controller.wait_for_shutdown(2)


@pytest.fixture
def sync(tmp_path, qapp, monkeypatch):
    monkeypatch.setattr(wallpaper_sync, "_DEBOUNCE_MS", 5)
    state_root = tmp_path / "stable"
    original = picture(tmp_path / "original.png")
    desktop = FakeDesktop(original)
    controllers = []

    def controller(**kwargs):
        syncer = WallpaperSyncController(backend=desktop, state_root=state_root, **kwargs)
        controllers.append(syncer)
        return syncer

    yield desktop, state_root, original, controller
    for syncer in controllers:
        shutdown(syncer)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows synchronous shell notifications")
def test_shutdown_services_sent_messages_without_running_queued_ui_work(sync, qtbot, monkeypatch):
    import ctypes as c
    from ctypes import wintypes as w

    # A private message-only window models the UI endpoint of SPIF_SENDCHANGE.
    # The worker must get a synchronous reply while the UI is waiting for it.
    user = c.WinDLL("user32", use_last_error=True)
    create = user.CreateWindowExW
    create.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, c.c_int, c.c_int, c.c_int, c.c_int,
                       w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p]
    create.restype = w.HWND
    send = user.SendMessageTimeoutW
    send.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM, w.UINT, w.UINT, c.POINTER(c.c_size_t)]
    send.restype = c.c_ssize_t
    destroy = user.DestroyWindow
    destroy.argtypes = [w.HWND]
    destroy.restype = w.BOOL
    hwnd = create(0, "STATIC", "restore", 0, 0, 0, 0, 0, -3, None, None, None)  # HWND_MESSAGE
    assert hwnd
    replies, callbacks = [], []

    def restore(**kwargs):
        size = c.c_size_t()
        if send(hwnd, 0x000E, 0, 0, 0, 1000, c.byref(size)):  # WM_GETTEXTLENGTH
            replies.append(size.value)
        return True

    try:
        syncer = sync[-1]()
        with qtbot.waitSignal(syncer._worker_completed):
            syncer.set_options(True, "owner", True)
        monkeypatch.setattr(syncer._worker._transaction, "restore", restore)
        QTimer.singleShot(0, lambda: callbacks.append("posted"))
        shutdown(syncer)
        assert replies == [len("restore")]
        assert not callbacks
        qtbot.waitUntil(lambda: callbacks == ["posted"])
    finally:
        assert destroy(hwnd)


def test_default_off_owner_only_and_400_ms_debounce(sync, tmp_path, qtbot, monkeypatch):
    desktop, _, _, controller = sync
    monkeypatch.setattr(wallpaper_sync, "_DEBOUNCE_MS", 400)
    candidate = picture(tmp_path / "candidate.png", 0xFF00FF00)
    calls = []
    syncer = controller(user_wallpaper=lambda *key: calls.append(key) or candidate)
    syncer.on_context_committed("A", "petA", "base", 1)
    qtbot.wait(20)
    assert (calls, desktop.snapshots, desktop.writes) == ([], 0, [])

    syncer.set_options(True, "A", False)
    syncer.on_context_committed("A", "petA", "old", 1)
    qtbot.wait(330)
    syncer.on_context_committed("A", "petA", "new", 1)
    syncer.on_context_committed("B", "petB", "other", 2)
    syncer.on_context_committed("A", "petA", "retired", 0)
    qtbot.wait(300)
    assert (calls, desktop.writes) == ([], [])
    qtbot.waitUntil(lambda: len(desktop.writes) == 1)
    assert calls == [("petA", "new"), ("petA", None)]
    shutdown(syncer)


def test_binding_precedence_validation_dedup_and_no_candidate(sync, tmp_path, qtbot):
    desktop, state_root, original, controller = sync
    local_form = picture(tmp_path / "form.png", 0xFFFF0000)
    local_pet = picture(tmp_path / "pet.jpg", 0xFF00FF00, format="JPEG")
    other_path = tmp_path / "same-bytes.bin"
    other_path.write_bytes(local_pet.read_bytes())
    official_form = picture(tmp_path / "official-form.png", 0xFF0000FF)
    official_pet = picture(tmp_path / "official-pet.png", 0xFFFFFFFF)
    corrupt = tmp_path / "corrupt.png"
    corrupt.write_bytes(local_form.read_bytes()[:20])
    wallpaper_sync.validate_local_wallpaper(local_form)
    with pytest.raises(ValueError):
        wallpaper_sync.validate_local_wallpaper(corrupt)
    local = {("pet", "base"): local_form, ("pet", "fallback"): corrupt, ("pet", None): local_pet}
    official = {("pet", "moon"): official_form, ("pet", None): official_pet}
    official_calls = []

    def request(pet, form, done):
        official_calls.append((pet, form))
        path = official.get((pet, form)) or official.get((pet, None))
        done(verified(path) if path is not None else None)

    syncer = controller(user_wallpaper=lambda *key: local.get(key), request_official=request)
    syncer.set_options(True, "owner", True)
    syncer.on_context_committed("owner", "pet", "base", 5)
    qtbot.waitUntil(lambda: len(desktop.writes) == 1)
    assert desktop.current.path.read_bytes() == local_form.read_bytes()
    assert official_calls == []

    syncer.on_context_committed("owner", "pet", "fallback", 5)
    qtbot.waitUntil(lambda: len(desktop.writes) == 2)
    assert desktop.current.path.suffix == ".jpg"
    local[("pet", None)] = other_path
    syncer.refresh()
    qtbot.waitUntil(lambda: syncer.message == "")
    assert len(desktop.writes) == 2

    local.clear()
    syncer.on_context_committed("owner", "pet", "moon", 5)
    qtbot.waitUntil(lambda: len(desktop.writes) == 3)
    assert desktop.current.path.read_bytes() == official_form.read_bytes()
    syncer.on_context_committed("owner", "pet", "cloud", 5)
    qtbot.waitUntil(lambda: len(desktop.writes) == 4)
    assert desktop.current.path.read_bytes() == official_pet.read_bytes()
    syncer.on_context_committed("owner", "noopt", "base", 6)
    qtbot.waitUntil(lambda: official_calls[-1] == ("noopt", "base"))
    qtbot.wait(15)
    assert len(desktop.writes) == 4
    assert journal(state_root)["original"]["snapshot"]["path"] == str(original)
    shutdown(syncer)
    assert len(desktop.writes) == 5
    assert desktop.current.path == original
    assert (desktop.current.style, desktop.current.tile) == ("10", "0")


def test_stale_official_results_owner_generation_options_and_migration(sync, tmp_path, qtbot):
    desktop, state_root, original, controller = sync
    images = {key: picture(tmp_path / f"{key}.png", 0xFF010000 + i)
              for i, key in enumerate(("old", "generation", "owner", "migration", "latest"))}
    pending = []
    live = {"A": ("petA", "old", 1), "B": ("petB", "base", 2)}
    syncer = controller(
        request_official=lambda pet, form, done: pending.append((pet, form, done)),
        context_is_current=lambda owner, pet, form, generation: live.get(owner) == (pet, form, generation),
    )
    syncer.set_options(True, "A", False)
    syncer.on_context_committed("A", *live["A"])
    syncer.on_context_committed("B", *live["B"])
    qtbot.waitUntil(lambda: len(pending) == 1)
    live["A"] = ("petA", "new", 2)
    pending[0][2](verified(images["old"]))
    qtbot.wait(15)
    assert not desktop.writes
    syncer.on_context_committed("A", *live["A"])
    qtbot.waitUntil(lambda: len(pending) == 2)

    syncer.set_options(True, "B", False)
    pending[1][2](verified(images["generation"]))
    qtbot.waitUntil(lambda: len(pending) == 3)
    assert pending[2][:2] == ("petB", "base")
    syncer.set_storage_migrating(True)
    pending[2][2](verified(images["owner"]))
    qtbot.wait(15)
    assert not desktop.writes
    syncer.set_storage_migrating(False)
    qtbot.waitUntil(lambda: len(pending) == 4)
    syncer.set_options(False, "B", False)
    pending[3][2](verified(images["migration"]))
    qtbot.wait(15)
    assert not desktop.writes
    syncer.set_options(True, "B", False)
    qtbot.waitUntil(lambda: len(pending) == 5)

    worker = threading.Thread(target=pending[4][2], args=(verified(images["latest"]),))
    worker.start()
    worker.join(timeout=1)
    qtbot.waitUntil(lambda: len(desktop.writes) == 1)
    assert desktop.current.path.parent == state_root / "applied"
    assert desktop.current.path.read_bytes() == images["latest"].read_bytes()
    assert desktop.current.path != images["latest"]

    syncer.on_instance_closed("B")
    syncer.on_context_committed("B", *live["B"])
    wait_state(qtbot, state_root, "idle")
    assert len(pending) == 5
    assert desktop.current.path == original
    assert journal(state_root)["state"] == "idle"
    live["B"] = ("petB", "base", 3)
    syncer.on_context_committed("B", *live["B"])
    qtbot.waitUntil(lambda: len(pending) == 6)
    pending[4][2](verified(images["owner"]))
    pending[5][2](verified(images["latest"]))
    qtbot.waitUntil(lambda: len(desktop.writes) == 3)
    assert desktop.current.path.read_bytes() == images["latest"].read_bytes()


@pytest.mark.parametrize("mode", ["changed_path", "changed_layout", "unsupported_mode"])
def test_manual_desktop_changes_yield_and_are_not_restored(sync, tmp_path, qtbot, mode):
    desktop, state_root, _, controller = sync
    candidate = picture(tmp_path / "candidate.png", 0xFF00BBFF)
    syncer = controller(user_wallpaper=lambda *_key: candidate)
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: syncer.message == "已更新桌面壁纸。")
    if mode == "changed_path":
        desktop.current = replace(desktop.current, path=picture(tmp_path / "manual.png", 0xFFFF0000))
    elif mode == "changed_layout":
        desktop.current = replace(desktop.current, style="6")
    else:
        desktop.snapshot_error = WallpaperUnsupportedError("fake slideshow")
    candidate = picture(tmp_path / "new-candidate.png", 0xFFCC88EE)
    syncer.refresh()
    expected = "当前 Windows 背景模式无法安全恢复" if mode == "unsupported_mode" else "已保留手动设置的壁纸"
    qtbot.waitUntil(lambda: expected in syncer.message)
    assert journal(state_root)["state"] == "released"
    syncer.set_options(False, "owner", False)
    wait_state(qtbot, state_root, "idle")
    assert len(desktop.writes) == 1
    assert journal(state_root)["state"] == "idle"


@pytest.mark.skipif(sys.platform != "win32", reason="requires a Windows journal reader without delete sharing")
def test_desktop_takeover_retries_journal_replace_while_reader_has_file_open(sync, tmp_path, qtbot, monkeypatch):
    desktop, state_root, _, controller = sync
    candidate = picture(tmp_path / "candidate.png", 0xFF00BBFF)
    syncer = controller(user_wallpaper=lambda *_key: candidate)
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: syncer.message == "已更新桌面壁纸。")

    journal_path = state_root / "journal.json"
    denied, reader_closed = threading.Event(), threading.Event()
    original_replace = wallpaper_sync.os.replace
    errors = []

    def watch_replace(source, destination):
        try:
            return original_replace(source, destination)
        except PermissionError as error:
            if destination == journal_path:
                errors.append(error.winerror)
                denied.set()
                assert reader_closed.wait(3)
            raise

    monkeypatch.setattr(wallpaper_sync.os, "replace", watch_replace)
    desktop.current = replace(desktop.current, style="6")
    candidate = picture(tmp_path / "new-candidate.png", 0xFFCC88EE)
    try:
        with journal_path.open("rb") as reader:
            syncer.refresh()
            qtbot.waitUntil(denied.is_set)
            assert json.load(reader)["state"] == "active"
    finally:
        reader_closed.set()
    qtbot.waitUntil(lambda: "已保留手动设置的壁纸" in syncer.message)
    assert len(errors) == 1 and errors[0] in {5, 32, 33}
    assert desktop.current.style == "6" and len(desktop.writes) == 1
    assert journal(state_root)["state"] == "released"


@pytest.mark.parametrize("winerror, attempts", [(5, 5), (None, 1)])
def test_permanent_journal_access_denial_preserves_previous_file(tmp_path, monkeypatch, winerror, attempts):
    target = tmp_path / "journal.json"
    target.write_bytes(b"original journal")
    failures, waits = [], []
    denial = PermissionError("injected permanent access denial")
    if winerror is not None:
        denial.winerror = winerror

    def fail_replace(source, destination):
        assert destination == target
        failures.append(source)
        raise denial

    monkeypatch.setattr(wallpaper_sync.os, "replace", fail_replace)
    monkeypatch.setattr(wallpaper_sync, "sleep", waits.append)
    with pytest.raises(PermissionError) as rejected:
        wallpaper_sync._atomic_write(target, b"replacement journal")
    assert rejected.value is denial
    assert len(failures) == attempts and len(set(failures)) == 1
    assert len(waits) == attempts - 1 and sum(waits) == pytest.approx(0.15 if winerror is not None else 0)
    assert target.read_bytes() == b"original journal"
    assert list(tmp_path.iterdir()) == [target]


def test_initial_unsupported_desktop_is_never_written(sync, tmp_path, qtbot):
    desktop, state_root, _, controller = sync
    desktop.snapshot_error = WallpaperUnsupportedError("fake Spotlight")
    candidate = picture(tmp_path / "candidate.png", 0xFFAABBCC)
    syncer = controller(user_wallpaper=lambda *_key: candidate)
    syncer.set_options(True, "owner", True)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: bool(syncer.message))
    assert not desktop.writes
    assert not state_root.exists()


def test_backup_failure_never_overwrites_and_refresh_retries(sync, tmp_path, qtbot, monkeypatch):
    desktop, state_root, original, controller = sync
    candidate = picture(tmp_path / "candidate.png", 0xFFFF9999)
    store = wallpaper_sync._atomic_write

    def fail_backup(path, data):
        if path.name.startswith("original-"):
            raise PermissionError("injected backup failure")
        store(path, data)

    monkeypatch.setattr(wallpaper_sync, "_atomic_write", fail_backup)
    syncer = controller(user_wallpaper=lambda *_key: candidate)
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: bool(syncer.message))
    assert desktop.current.path == original
    assert not desktop.writes
    assert not (state_root / "journal.json").exists()
    monkeypatch.setattr(wallpaper_sync, "_atomic_write", store)
    syncer.refresh()
    qtbot.waitUntil(lambda: len(desktop.writes) == 1)


@pytest.mark.parametrize("setter_changed_desktop", [False, True])
def test_restart_recovers_interrupted_apply(sync, tmp_path, qtbot, setter_changed_desktop):
    desktop, state_root, original, controller = sync
    candidate = picture(tmp_path / "candidate.png", 0xFF11FF33)
    desktop.fail_before_write = not setter_changed_desktop
    desktop.fail_after_write = setter_changed_desktop
    syncer = controller(user_wallpaper=lambda *_key: candidate)
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: bool(syncer.message))
    previous = journal(state_root)
    assert previous["pending_apply"] and previous["last_applied"] is None
    shutdown(syncer)

    desktop.fail_before_write = desktop.fail_after_write = False
    restarted = controller()
    restarted.set_options(False, "owner", False)
    wait_state(qtbot, state_root, "idle")
    assert desktop.current.path == original
    assert len(desktop.writes) == (2 if setter_changed_desktop else 0)
    assert journal(state_root)["state"] == "idle"


@pytest.mark.parametrize("error_type, detail", [
    (OSError, "temporarily unavailable"),
    (WallpaperUnavailableError, "remote session"),
    (WallpaperUnavailableError, "conflicting registry and SPI paths"),
])
def test_restore_snapshot_failure_is_retried_at_next_start_even_when_enabled(sync, tmp_path, qtbot, error_type, detail):
    desktop, state_root, original, controller = sync
    candidate = picture(tmp_path / "candidate.png", 0xFF00FF00)
    bytes_before = original.read_bytes()
    syncer = controller(user_wallpaper=lambda *_key: candidate)
    syncer.set_options(True, "owner", True)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: len(desktop.writes) == 1)

    desktop.snapshot_error = error_type(detail)
    shutdown(syncer)
    previous = journal(state_root)
    assert previous["state"] == "restore_pending"
    assert previous["original"] and previous["last_applied"]
    unavailable_restart = controller()
    unavailable_restart.set_options(True, "owner", True)
    qtbot.waitUntil(lambda: "原壁纸恢复失败" in unavailable_restart.message)
    assert journal(state_root) == previous
    assert len(desktop.writes) == 1
    shutdown(unavailable_restart)
    original.unlink()
    desktop.snapshot_error = None

    restarted = controller()
    restarted.set_options(True, "owner", True)
    wait_state(qtbot, state_root, "idle")
    assert len(desktop.writes) == 2
    assert desktop.current.path.parent == state_root
    assert desktop.current.path.read_bytes() == bytes_before
    assert journal(state_root)["state"] == "idle"


@pytest.mark.parametrize("cause", ["manual_picture", "confirmed_slideshow", "owner_closed"])
def test_confirmed_manual_change_remains_released_while_following_enabled(sync, tmp_path, qtbot, cause):
    desktop, state_root, _, controller = sync
    candidate = picture(tmp_path / "candidate.png", 0xFF07FF00)
    manual = picture(tmp_path / "manual.png", 0xFFFFFF04)
    syncer = controller(user_wallpaper=lambda *_key: candidate)
    syncer.set_options(True, "A", True)
    syncer.on_context_committed("A", "petA", "base", 1)
    qtbot.waitUntil(lambda: len(desktop.writes) == 1)

    if cause != "owner_closed":
        desktop.fail_before_write = True
        shutdown(syncer)
        assert journal(state_root)["state"] == "restore_pending"
        desktop.fail_before_write = False
        syncer = controller(user_wallpaper=lambda *_key: candidate)
    desktop.current = replace(desktop.current, path=manual)
    if cause == "confirmed_slideshow":
        desktop.snapshot_error = WallpaperUnsupportedError("known slideshow mode")
    if cause == "owner_closed":
        syncer.on_instance_closed("A")
        syncer.set_options(True, None, True)
    syncer.set_options(True, "B", True)
    syncer.on_context_committed("B", "petB", "base", 2)
    qtbot.waitUntil(lambda: "已保留手动设置的壁纸" in syncer.message)
    assert journal(state_root)["state"] == "released"
    assert desktop.current.path == manual
    assert len(desktop.writes) == 1

    desktop.snapshot_error = None
    syncer.set_options(False, "B", True)
    wait_state(qtbot, state_root, "idle")
    assert journal(state_root)["state"] == "idle"
    syncer.set_options(True, "B", True)
    qtbot.waitUntil(lambda: len(desktop.writes) == 2)
    assert journal(state_root)["original"]["snapshot"]["path"] == str(manual)


def test_unreadable_managed_copy_keeps_restore_pending(sync, tmp_path, qtbot, monkeypatch):
    desktop, state_root, original, controller = sync
    candidate = picture(tmp_path / "candidate.png", 0xFF1577F0)
    syncer = controller(user_wallpaper=lambda *_key: candidate)
    syncer.set_options(True, "owner", True)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: len(desktop.writes) == 1)
    read = wallpaper_sync._read_bounded
    blocked_path = desktop.current.path

    def blocked(path):
        if path == blocked_path:
            raise PermissionError("simulated temporarily locked managed image")
        return read(path)

    monkeypatch.setattr(wallpaper_sync, "_read_bounded", blocked)
    syncer.set_options(False, "owner", True)
    qtbot.waitUntil(lambda: "原壁纸恢复失败" in syncer.message)
    assert journal(state_root)["state"] == "restore_pending"
    assert len(desktop.writes) == 1
    monkeypatch.setattr(wallpaper_sync, "_read_bounded", read)
    syncer.restore()
    wait_state(qtbot, state_root, "idle")
    assert desktop.current.path == original


@pytest.mark.parametrize("invalid", [b"corrupt data", b"[" * 4096, b" " * (1024 * 1024 + 1)])
def test_corrupt_journal_is_retained_and_blocks_desktop_changes(sync, tmp_path, qtbot, invalid):
    desktop, state_root, _, controller = sync
    candidate = picture(tmp_path / "candidate.png", 0xFFFF8000)
    state_root.mkdir()
    journal_path = state_root / "journal.json"
    journal_path.write_bytes(invalid)
    syncer = controller(user_wallpaper=lambda *_key: candidate)
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: "备份或应用失败" in syncer.message)
    assert not desktop.writes
    assert desktop.snapshots == 0
    assert journal_path.read_bytes() == invalid


@pytest.mark.parametrize("format", ["PNG", "WEBP"])
def test_official_result_rechecks_exact_verified_bytes_before_processing(sync, tmp_path, qtbot, format):
    desktop, state_root, original, controller = sync
    candidate = picture(tmp_path / f"official.{format.lower()}", 0xFFFF00FF, format=format)
    pending = []
    syncer = controller(request_official=lambda pet, form, done: pending.append(done))
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: len(pending) == 1)
    pending[0](verified(candidate))
    # The client verified the cached object, but it changes before the queued GUI callback runs.
    picture(candidate, 0xFFFFFF00, format=format)
    qtbot.waitUntil(lambda: "官方壁纸文件无法读取" in syncer.message)
    assert desktop.current.path == original
    assert not state_root.exists()

    syncer.refresh()
    qtbot.waitUntil(lambda: len(pending) == 2)
    pending[1](verified(candidate))
    qtbot.waitUntil(lambda: len(desktop.writes) == 1)
    assert desktop.current.path.suffix == ".png"


def test_manual_choice_survives_disable_and_restart_and_can_opt_in_again(sync, tmp_path, qtbot):
    desktop, state_root, _, controller = sync
    automatic = picture(tmp_path / "automatic.png", 0xFFCA3886)
    manual = picture(tmp_path / "manual.webp", 0xFFBD46AE, format="WEBP")
    syncer = controller(user_wallpaper=lambda *_key: automatic)
    syncer.set_options(True, "owner", True)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: len(desktop.writes) == 1)

    assert syncer.set_manual_wallpaper(manual, verified(manual).sha256)
    qtbot.waitUntil(lambda: syncer.message == "已设置桌面壁纸。")
    manual_snapshot = desktop.current
    assert manual_snapshot.path.parent == state_root / "applied"
    assert manual_snapshot.path.suffix == ".png"
    assert journal(state_root)["state"] == "released"
    shutdown(syncer)

    restarted = controller(user_wallpaper=lambda *_key: automatic)
    restarted.set_options(True, "owner", True)
    restarted.on_context_committed("owner", "pet", "new-form", 2)
    qtbot.waitUntil(lambda: "已保留手动设置的壁纸" in restarted.message)
    assert desktop.current == manual_snapshot
    assert len(desktop.writes) == 2
    restarted.set_options(False, "owner", True)
    wait_state(qtbot, state_root, "idle")
    assert desktop.current == manual_snapshot

    assert restarted.set_manual_wallpaper(manual, verified(manual).sha256)
    wait_state(qtbot, state_root, "released")
    restarted.set_options(True, "owner", True)
    qtbot.waitUntil(lambda: restarted.message == "已更新桌面壁纸。")
    assert desktop.current.path.read_bytes() == automatic.read_bytes()


def test_manual_set_rejects_unsupported_mode_and_wrong_digest(sync, tmp_path, qtbot):
    desktop, state_root, original, controller = sync
    candidate = picture(tmp_path / "manual.png", 0xFF999955)
    syncer = controller()
    assert syncer.set_manual_wallpaper(candidate, "0" * 64)
    qtbot.waitUntil(lambda: "备份或应用失败" in syncer.message)
    assert not desktop.writes
    desktop.snapshot_error = WallpaperUnsupportedError("explicit solid background")
    assert syncer.set_manual_wallpaper(candidate, verified(candidate).sha256)
    qtbot.waitUntil(lambda: "背景模式" in syncer.message)
    assert desktop.current.path == original
    assert not state_root.exists()
    assert not desktop.writes


def test_manual_choice_keeps_new_desktop_if_source_changes_during_backup(sync, tmp_path, qtbot, monkeypatch):
    desktop, state_root, original, controller = sync
    candidate = picture(tmp_path / "manual.png", 0xFF999955)
    snapshot = desktop.snapshot

    def changing_snapshot():
        if desktop.snapshots == 1:
            picture(original, 0xFFA1B2C3)
        return snapshot()

    monkeypatch.setattr(desktop, "snapshot", changing_snapshot)
    syncer = controller()
    assert syncer.set_manual_wallpaper(candidate, verified(candidate).sha256)
    qtbot.waitUntil(lambda: "桌面壁纸已由其他操作更改" in syncer.message)
    assert not desktop.writes
    shutdown(syncer)
    restarted = controller()
    restarted.set_options(True, "owner", False)
    wait_state(qtbot, state_root, "released")
    assert desktop.current.path == original


@pytest.mark.parametrize("native_write_succeeded", [False, True])
def test_interrupted_manual_choice_recovers_native_outcome(sync, tmp_path, qtbot, native_write_succeeded):
    desktop, state_root, original, controller = sync
    automatic = picture(tmp_path / "automatic.png", 0xFFDDAAEA)
    manual = picture(tmp_path / "manual.png", 0xFF00AB12)
    syncer = controller(user_wallpaper=lambda *_key: automatic)
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: len(desktop.writes) == 1)

    desktop.fail_before_write = not native_write_succeeded
    desktop.fail_after_write = native_write_succeeded
    assert syncer.set_manual_wallpaper(manual, verified(manual).sha256)
    qtbot.waitUntil(lambda: "备份或应用失败" in syncer.message)
    assert journal(state_root)["state"] == "manual_pending"
    shutdown(syncer)

    desktop.fail_before_write = desktop.fail_after_write = False
    restarted = controller()
    restarted.set_options(False, "owner", False)
    wait_state(qtbot, state_root, "idle")
    expected = manual if native_write_succeeded else original
    assert desktop.current.path.read_bytes() == expected.read_bytes()
    assert len(desktop.writes) == 2


def test_webp_is_validated_and_converted_to_a_stable_png(sync, tmp_path, qtbot):
    desktop, state_root, _, controller = sync
    candidate = picture(tmp_path / "candidate.webp", 0xFFFFFF00, format="WEBP")
    syncer = controller(user_wallpaper=lambda *_key: candidate)
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: len(desktop.writes) == 1)
    assert desktop.current.path.parent == state_root / "applied"
    assert desktop.current.path.suffix == ".png"
    assert desktop.current.path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.skipif(sys.platform != "win32", reason="requires the Windows COM entry point")
def test_wallpaper_worker_initializes_com_once_and_keeps_gui_responsive(sync, tmp_path, qtbot, monkeypatch):
    desktop, _, _, controller = sync
    candidate = picture(tmp_path / "candidate.webp", 0xFFDE1DA5, format="WEBP")
    entered = threading.Event()
    release = threading.Event()
    calls = []
    gui = threading.get_ident()
    original_read = wallpaper_sync._read_picture
    original_snapshot, original_apply = desktop.snapshot, desktop.apply

    class Ole:
        @staticmethod
        def handle_initialize(unused, mode):
            calls.append(("CoInitializeEx", threading.get_ident(), mode))
            return 0

        @staticmethod
        def handle_uninitialize():
            calls.append(("CoUninitialize", threading.get_ident()))

    class COMCall:
        def __init__(self, call):
            self.call = call

        def __call__(self, *args):
            return self.call(*args)

    ole = Ole()
    ole.CoInitializeEx = COMCall(ole.handle_initialize)
    ole.CoUninitialize = COMCall(ole.handle_uninitialize)
    original_win_dll = windows_wallpaper.ctypes.WinDLL
    monkeypatch.setattr(windows_wallpaper.ctypes, "WinDLL",
                        lambda name, **kw: ole if name == "ole32" else original_win_dll(name, **kw))

    def read(path, **options):
        calls.append(("decode", threading.get_ident()))
        if path == candidate and not entered.is_set():
            entered.set()
            if not release.wait(3):
                raise OSError("GUI failed to release worker")
        return original_read(path, **options)

    def snapshot():
        with windows_wallpaper.desktop_wallpaper_apartment():
            calls.append(("snapshot", threading.get_ident()))
            return original_snapshot()

    def apply(target, *, expected):
        calls.append(("apply", threading.get_ident()))
        return original_apply(target, expected=expected)

    monkeypatch.setattr(wallpaper_sync, "_read_picture", read)
    monkeypatch.setattr(desktop, "snapshot", snapshot)
    monkeypatch.setattr(desktop, "apply", apply)
    syncer = controller(user_wallpaper=lambda *_key: candidate)
    validated = []
    syncer.validate_binding(candidate, lambda: validated.append(threading.get_ident()))
    qtbot.waitUntil(entered.is_set)
    gui_tick = []
    QTimer.singleShot(0, lambda: gui_tick.append(True))
    try:
        qtbot.waitUntil(lambda: bool(gui_tick))
        assert not validated
    finally:
        release.set()
    qtbot.waitUntil(lambda: validated == [gui])

    syncer.set_options(True, "owner", True)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: syncer.message == "已更新桌面壁纸。")
    assert desktop.current.path.suffix == ".png"
    syncer.restore()
    qtbot.waitUntil(lambda: syncer.message == "已恢复原桌面壁纸。")
    shutdown(syncer)
    worker_id = calls[0][1]
    assert worker_id != gui and all(call[1] == worker_id for call in calls)
    assert calls[0] == ("CoInitializeEx", worker_id, 2)
    assert calls[-1] == ("CoUninitialize", worker_id)
    assert [call[0] for call in calls].count("CoInitializeEx") == 1
    assert [call[0] for call in calls].count("apply") == 2


@pytest.mark.parametrize("change", ["new_desktop", "new_generation"])
def test_change_during_wallpaper_preparation_wins(change, sync, tmp_path, qtbot, monkeypatch):
    desktop, _, original, controller = sync
    candidate = picture(tmp_path / "candidate.png", 0xFFA1A2A3)
    external = picture(tmp_path / "external.png", 0xFFE3E4E5)
    prepare_started, proceed = threading.Event(), threading.Event()
    read = wallpaper_sync._read_picture
    live_generation = [1]

    def paused(path, **options):
        if path == candidate:
            prepare_started.set()
            if not proceed.wait(3):
                raise OSError("Wallpaper test worker did not resume")
        return read(path, **options)

    monkeypatch.setattr(wallpaper_sync, "_read_picture", paused)
    syncer = controller(user_wallpaper=lambda *_key: candidate,
                        context_is_current=lambda *key: key[-1] == live_generation[0])
    syncer.set_options(True, "owner", False)
    with qtbot.waitSignal(syncer._worker_completed, check_params_cb=lambda work, _: work.kind == "local"):
        syncer.on_context_committed("owner", "pet", "base", 1)
        qtbot.waitUntil(prepare_started.is_set)
        if change == "new_desktop":
            desktop.current = replace(desktop.current, path=external)
        else:
            # No context-committed event yet. The final GUI authorization
            # must also check the live generation.
            live_generation[0] = 2
        proceed.set()
    assert desktop.current.path == (external if change == "new_desktop" else original)
    assert desktop.writes == []


def test_late_official_download_after_showcase_commit_cannot_replace_retained_form(sync, tmp_path, qtbot):
    desktop, _, _, controller = sync
    old = picture(tmp_path / "previous.png", 0xFF000011)
    retained = picture(tmp_path / "retained.png", 0xFF000022)
    callbacks = {}
    syncer = controller(request_official=lambda pet, form, done: callbacks.update({form: done}))
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "pet", "previous", 3)
    qtbot.waitUntil(lambda: "previous" in callbacks)
    syncer.on_context_committed("owner", "pet", "retained", 3)
    qtbot.waitUntil(lambda: "retained" in callbacks)
    callbacks["previous"](verified(old))
    callbacks["retained"](verified(retained))
    qtbot.waitUntil(lambda: len(desktop.writes) > 0)
    assert [write.path.read_bytes() for write in desktop.writes] == [retained.read_bytes()]


def test_external_change_while_official_download_is_pending_wins(sync, tmp_path, qtbot):
    desktop, _, _, controller = sync
    candidate = picture(tmp_path / "official.png", 0xFF100ABC)
    external = picture(tmp_path / "external.png", 0xFF111AAA)
    pending = []
    syncer = controller(request_official=lambda _pet, _form, done: pending.append(done))
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: len(pending) == 1)
    desktop.current = replace(desktop.current, path=external)
    pending[0](verified(candidate))
    qtbot.waitUntil(lambda: "已保留手动设置的壁纸" in syncer.message)
    assert desktop.current.path == external
    assert desktop.writes == []


def test_restore_checks_desktop_after_verifying_backup(sync, tmp_path, qtbot, monkeypatch):
    desktop, state_root, _, controller = sync
    candidate = picture(tmp_path / "automatic.png", 0xFF0000FF)
    external = picture(tmp_path / "external.png", 0xFF00FFFF)
    syncer = controller(user_wallpaper=lambda *_key: candidate)
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: syncer.message == "已更新桌面壁纸。")
    verify = wallpaper_sync._DesktopTransaction._verify
    verifying, proceed = threading.Event(), threading.Event()

    def interrupted_verify(self, copy):
        result = verify(self, copy)
        if copy.filename.startswith("original-"):
            verifying.set()
            if not proceed.wait(3):
                raise OSError("Wallpaper restore test worker did not resume")
        return result

    monkeypatch.setattr(wallpaper_sync._DesktopTransaction, "_verify", interrupted_verify)
    with qtbot.waitSignal(syncer._worker_completed, check_params_cb=lambda work, _: work.kind == "restore"):
        syncer.restore()
        qtbot.waitUntil(verifying.is_set)
        desktop.current = replace(desktop.current, path=external)
        proceed.set()
    assert desktop.current.path == external
    assert len(desktop.writes) == 1
    assert journal(state_root)["state"] == "released"


@pytest.mark.parametrize("transition", ["reopen", "replace_owner", "restore_without_owner"])
def test_new_owner_cancels_stalled_owner_loss_restore(sync, tmp_path, qtbot, monkeypatch, transition):
    desktop, state_root, original, controller = sync
    first = picture(tmp_path / "first.png", 0xFF0987A1)
    latest = picture(tmp_path / "latest.png", 0xFF9A87B1)
    verify = wallpaper_sync._DesktopTransaction._verify
    verifying, proceed = threading.Event(), threading.Event()

    def blocked_verify(self, copy):
        if copy.filename.startswith("original-") and not verifying.is_set():
            verifying.set()
            if not proceed.wait(3):
                raise OSError("Test did not resume owner loss backup verification")
        return verify(self, copy)

    syncer = controller(user_wallpaper=lambda _pet, form: first if form == "first" else latest)
    syncer.set_options(True, "A", False)
    syncer.on_context_committed("A", "pet", "first", 1)
    qtbot.waitUntil(lambda: syncer.message == "已更新桌面壁纸。")
    monkeypatch.setattr(wallpaper_sync._DesktopTransaction, "_verify", blocked_verify)
    syncer.on_instance_closed("A")
    if transition == "restore_without_owner":
        syncer.set_options(True, None, False)
    try:
        qtbot.waitUntil(verifying.is_set)
        assert journal(state_root)["state"] == "restore_pending"
        owner = "A" if transition == "reopen" else "B"
        syncer.set_options(True, owner, False)
        syncer.on_context_committed(owner, "pet", "latest", 2)
    finally:
        proceed.set()
    qtbot.waitUntil(lambda: len(desktop.writes) >= 2)
    assert len(desktop.writes) == 2
    assert all(write.path != original for write in desktop.writes)
    assert desktop.current.path.read_bytes() == latest.read_bytes()


def test_wallpaper_reclaim_protects_live_fallback_and_deletes_only_managed_copies(sync, tmp_path, qtbot):
    desktop, state_root, original, controller = sync
    fallback_bytes = original.read_bytes()
    candidate = picture(tmp_path / "automatic.png", 0xFF00AABB)
    syncer = controller(user_wallpaper=lambda *_key: candidate)
    syncer.set_options(True, "owner", False)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: syncer.message == "已更新桌面壁纸。")
    applied_copy = desktop.current.path
    backup = state_root / journal(state_root)["original"]["backup"]["filename"]
    unowned = state_root / "my-wallpaper.png"
    unowned.write_bytes(fallback_bytes)
    invalid = state_root / f"original-{'0' * 64}.png"
    invalid.write_bytes(fallback_bytes)
    original.unlink()
    syncer.restore()
    qtbot.waitUntil(lambda: syncer.message == "已恢复原桌面壁纸。")
    assert journal(state_root)["state"] == "idle"
    assert desktop.current.path == backup
    assert backup.read_bytes() == fallback_bytes
    assert not applied_copy.exists()
    assert unowned.exists() and invalid.exists()

    desktop.current = replace(desktop.current, path=unowned)
    syncer.set_options(False, "owner", False)
    qtbot.waitUntil(lambda: not backup.exists())
    assert unowned.read_bytes() == fallback_bytes


def test_wallpaper_reclaim_preserves_source_of_pending_operation(sync, tmp_path, qtbot, monkeypatch):
    desktop, state_root, _, controller = sync
    first = picture(tmp_path / "first.png", 0xFF56789A)
    second = picture(tmp_path / "second.png", 0xFFAABBCC)
    second_digest = verified(second).sha256
    state_root.mkdir()
    pending = state_root / f"original-{second_digest}.png"
    pending.write_bytes(second.read_bytes())
    reclaim = wallpaper_sync._DesktopTransaction.reclaim
    reclaiming, proceed = threading.Event(), threading.Event()

    def paused_reclaim(self, has_pending, active_paths):
        if len(desktop.writes) == 1:
            reclaiming.set()
            if not proceed.wait(3):
                raise OSError("Wallpaper reclaim test worker did not resume")
        return reclaim(self, has_pending, active_paths)

    monkeypatch.setattr(wallpaper_sync._DesktopTransaction, "reclaim", paused_reclaim)
    syncer = controller()
    assert syncer.set_manual_wallpaper(first, verified(first).sha256)
    qtbot.waitUntil(reclaiming.is_set)
    assert syncer.set_manual_wallpaper(pending, second_digest)
    proceed.set()
    qtbot.waitUntil(lambda: syncer.message == "已设置桌面壁纸。")
    assert len(desktop.writes) == 2
    assert desktop.current.path.read_bytes() == second.read_bytes()


@pytest.mark.parametrize("change", ["desktop", "registry", "unavailable", "replacement", "pending", "pending_claim"])
def test_wallpaper_reclaim_claims_before_final_checks_and_preserves_protected_copy(sync, tmp_path, monkeypatch, change):
    desktop, state_root, _, _ = sync
    transaction = wallpaper_sync._DesktopTransaction(state_root, desktop)
    source = picture(tmp_path / "managed.png", 0xFF437A89)
    copy = transaction._store(wallpaper_sync._read_picture(source), "original")
    candidate = transaction._copy_path(copy)
    quarantine = candidate.with_name(f"{wallpaper_sync._RECLAIM_PREFIX}{candidate.name}")
    claimed = quarantine / candidate.name
    load = transaction.load
    reads = 0
    pending = False

    def change_during_final_journal_read():
        nonlocal reads, pending
        record = load()
        reads += 1
        if reads == 2:
            assert not candidate.exists()
            assert claimed.read_bytes() == source.read_bytes()
            if change == "desktop":
                desktop.current = replace(desktop.current, path=candidate)
            elif change == "registry":
                desktop.current = replace(desktop.current, registry_path=candidate)
            elif change == "unavailable":
                desktop.current = replace(desktop.current, registry_path=claimed)
                desktop.snapshot_error = WallpaperUnavailableError("Windows state is unknown")
            elif change == "pending_claim":
                desktop.current = replace(desktop.current, spi_path=claimed)
                pending = True
            elif change == "replacement":
                candidate.write_bytes(b"external replacement at the original name")
        return record

    if change == "pending":
        snapshot = desktop.snapshot

        def queue_during_snapshot():
            nonlocal pending
            if claimed.exists():
                pending = True
            return snapshot()

        monkeypatch.setattr(desktop, "snapshot", queue_during_snapshot)
    monkeypatch.setattr(transaction, "load", change_during_final_journal_read)
    transaction.reclaim(lambda: pending, ())
    assert reads == 2
    if change == "replacement":
        transaction.recover_claims()
        assert candidate.read_bytes() == b"external replacement at the original name"
        assert claimed.read_bytes() == source.read_bytes()
    elif change in {"unavailable", "pending_claim"}:
        assert claimed.read_bytes() == source.read_bytes()
        if change == "unavailable":
            assert candidate.samefile(claimed)
            desktop.snapshot_error = None
        transaction.recover_claims()
        assert claimed.exists()
        desktop.current = WallpaperSnapshot(source, "10", "0")
        transaction.recover_claims()
        assert candidate.read_bytes() == source.read_bytes()
        assert not quarantine.exists()
    else:
        assert candidate.read_bytes() == source.read_bytes()
        assert not quarantine.exists()


def test_wallpaper_startup_returns_interrupted_claim_before_reclaiming_live_copy(sync, tmp_path, qtbot):
    desktop, state_root, _, controller = sync
    transaction = wallpaper_sync._DesktopTransaction(state_root, desktop)
    source = picture(tmp_path / "managed.png", 0xFF243A89)
    copy = transaction._store(wallpaper_sync._read_picture(source), "original")
    candidate = transaction._copy_path(copy)
    quarantine = candidate.with_name(f"{wallpaper_sync._RECLAIM_PREFIX}{candidate.name}")
    quarantine.mkdir()
    candidate.rename(quarantine / candidate.name)
    desktop.current = replace(desktop.current, path=candidate)

    restarted = controller()
    with qtbot.waitSignal(restarted._worker_completed, check_params_cb=lambda work, _: work.kind == "reconcile"):
        restarted.set_options(True, "owner", False)
    assert candidate.read_bytes() == source.read_bytes()
    assert not quarantine.exists()
    assert not desktop.writes


@pytest.mark.parametrize("field", ["path", "registry_path", "spi_path"])
@pytest.mark.parametrize("at_startup", [False, True], ids=["during-reclaim", "startup"])
def test_live_quarantine_path_survives_reclaim_and_startup(sync, tmp_path, qtbot, monkeypatch, field, at_startup):
    desktop, state_root, original, controller = sync
    transaction = wallpaper_sync._DesktopTransaction(state_root, desktop)
    picture = wallpaper_sync._read_picture(original)
    candidate = transaction._copy_path(transaction._store(picture, "applied"))
    quarantine = candidate.with_name(f"{wallpaper_sync._RECLAIM_PREFIX}{candidate.name}")
    claimed = quarantine / candidate.name

    if at_startup:
        quarantine.mkdir()
        candidate.rename(claimed)
        desktop.current = replace(desktop.current, **{field: claimed})
        restarted = controller()
        with qtbot.waitSignal(restarted._worker_completed, check_params_cb=lambda work, _: work.kind == "reconcile"):
            restarted.set_options(True, "owner", False)
    else:
        load = transaction.load

        def select_claim_during_reclamation():
            record = load()
            if claimed.exists():
                desktop.current = replace(desktop.current, **{field: claimed})
            return record

        monkeypatch.setattr(transaction, "load", select_claim_during_reclamation)
        transaction.reclaim(lambda: False, ())

    assert getattr(desktop.current, field) == claimed
    assert claimed.read_bytes() == original.read_bytes()
    assert not candidate.exists() and not desktop.writes

    desktop.current = WallpaperSnapshot(original, "10", "0", original, original)
    transaction.recover_claims()
    assert candidate.read_bytes() == original.read_bytes()
    assert not quarantine.exists()


@pytest.mark.parametrize("takeover", [False, True])
def test_windows_spi_guard_rechecks_after_native_snapshot(tmp_path, monkeypatch, takeover):
    previous = WallpaperSnapshot(picture(tmp_path / "current.png"), "10", "0")
    target = WallpaperSnapshot(picture(tmp_path / "next.png"), "10", "0")
    external = WallpaperSnapshot(picture(tmp_path / "external.png"), "10", "0")
    permit = threading.Event()
    permit.set()
    spi_calls = []

    def snapshot(self):
        permit.clear()
        return external if takeover else previous

    monkeypatch.setattr(windows_wallpaper.WindowsDesktopWallpaperBackend, "snapshot", snapshot)
    monkeypatch.setattr(windows_wallpaper, "_spi", lambda *args: spi_calls.append(args))
    backend = windows_wallpaper.WindowsDesktopWallpaperBackend()
    if takeover:
        with pytest.raises(windows_wallpaper.WallpaperChangedError):
            backend.apply_authorized(target, expected=previous, authorized=permit.is_set)
    else:
        assert not backend.apply_authorized(target, expected=previous, authorized=permit.is_set)
    assert not spi_calls


@pytest.mark.parametrize("shutting_down", [False, True])
def test_stalled_manual_wallpaper_job_handles_refresh_and_bounded_teardown(
    sync, tmp_path, qtbot, monkeypatch, shutting_down,
):
    desktop, _, original, controller = sync
    candidate = picture(tmp_path / "manual.png", 0xFF00FFC1)
    read = wallpaper_sync._read_picture
    preparing, proceed = threading.Event(), threading.Event()

    def paused_read(path, **options):
        if path == candidate:
            preparing.set()
            if not proceed.wait(3):
                raise OSError("Wallpaper test worker did not resume")
        return read(path, **options)

    monkeypatch.setattr(wallpaper_sync, "_read_picture", paused_read)
    syncer = controller()
    assert syncer.set_manual_wallpaper(candidate, verified(candidate).sha256)
    try:
        qtbot.waitUntil(preparing.is_set)
        if shutting_down:
            syncer.shutdown()
            assert not syncer.wait_for_shutdown(0.01)
        else:
            syncer.refresh()
    finally:
        proceed.set()
    if shutting_down:
        assert syncer.wait_for_shutdown(2)
        assert desktop.current.path == original and not desktop.writes
    else:
        qtbot.waitUntil(lambda: syncer.message == "已设置桌面壁纸。")
        assert desktop.current.path.read_bytes() == candidate.read_bytes()


@pytest.mark.parametrize("manual_takeover", [False, True])
def test_shutdown_timeout_persists_restore_intent_for_follow_enabled_restart(sync, tmp_path, qtbot, monkeypatch, manual_takeover):
    desktop, state_root, original, controller = sync
    automatic = picture(tmp_path / "automatic.png", 0xFFA4AABB)
    external = picture(tmp_path / "external.png", 0xFFEE3456)
    syncer = controller(user_wallpaper=lambda *_: automatic)
    syncer.set_options(True, "owner", True)
    syncer.on_context_committed("owner", "pet", "base", 1)
    qtbot.waitUntil(lambda: syncer.message == "已更新桌面壁纸。")

    entered, release = threading.Event(), threading.Event()
    execute = wallpaper_sync._WallpaperWorker._execute

    def interrupted_execute(worker, work, apartment_error):
        if worker is syncer._worker:
            if work.kind == "validate":
                entered.set()
                assert release.wait(3)
            elif worker._closing and work.kind == "restore":
                # Model process exit before the queued shutdown job starts.
                return wallpaper_sync._Result()
        return execute(worker, work, apartment_error)

    monkeypatch.setattr(wallpaper_sync._WallpaperWorker, "_execute", interrupted_execute)
    syncer.validate_binding(automatic, lambda: None)
    intent = state_root / wallpaper_sync._RESTORE_PENDING_NAME
    try:
        qtbot.waitUntil(entered.is_set)
        # On Windows this open reader also denies a rename over the journal.
        with (state_root / "journal.json").open("rb"):
            syncer.shutdown()
            assert not syncer.wait_for_shutdown(0.01)
        assert journal(state_root)["state"] == "active"
        assert intent.read_bytes() == b"restore_pending\n"
    finally:
        release.set()
    assert syncer.wait_for_shutdown(2)
    if manual_takeover:
        desktop.current = replace(desktop.current, path=external)

    restarted = controller()
    with qtbot.waitSignal(restarted._worker_completed, check_params_cb=lambda work, _: work.kind == "reconcile"):
        restarted.set_options(True, "owner", True)
    assert not intent.exists()
    assert journal(state_root)["state"] == ("released" if manual_takeover else "idle")
    assert desktop.current.path == (external if manual_takeover else original)
    assert len(desktop.writes) == (1 if manual_takeover else 2)


def test_v28_failed_com_apartment_does_not_accumulate_tracebacks_or_lose_backup(tmp_path, monkeypatch):
    failure = OSError("COM initialization failed")
    transaction = wallpaper_sync._DesktopTransaction(tmp_path, object())
    backup = tmp_path / "original.png"
    backup.write_bytes(b"original wallpaper")
    transaction.restore_intent_path.write_bytes(b"restore_pending\n")
    results, attempts = [], []

    def apartment():
        attempts.append(threading.get_ident())
        raise failure

    def complete(work, result):
        results.append(result)
        if len(results) < 1000:
            worker.submit("restore", wallpaper_sync._Work("restore", work.epoch + 1, threading.Event()))
        else:
            worker.close(None)

    monkeypatch.setattr(wallpaper_sync, "desktop_wallpaper_apartment", apartment)
    worker = wallpaper_sync._WallpaperWorker(transaction, complete, lambda _: None)
    worker.submit("restore", wallpaper_sync._Work("restore", 1, threading.Event()))
    try:
        assert worker.wait(10)
    finally:
        worker.close(None)
    assert len(attempts) == 1 and attempts[0] != threading.get_ident()
    assert len(results) == 1000 and len({id(result) for result in results}) == 1000
    assert all("备份已保留" in result.message for result in results)
    assert backup.read_bytes() == b"original wallpaper"
    assert transaction.restore_intent_path.read_bytes() == b"restore_pending\n"
    depth, trace = 0, failure.__traceback__
    while trace:
        depth += 1
        trace = trace.tb_next
    assert depth <= 3
