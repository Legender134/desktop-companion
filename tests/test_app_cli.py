from io import StringIO
import json
import sys
import threading

import pytest

from shiyi_desktop_pet.app import main, parse_args, run_self_test, _write_stdout
from shiyi_desktop_pet.logging_setup import configure_logging, install_exception_hook
from shiyi_desktop_pet.single_instance import SingleInstanceGuard

from app_support import (
    FakeHook,
    FakeStartup,
    FakeTray,
    GuardSpy,
    MemorySettingsStore,
    _catalog,
)


@pytest.fixture(autouse=True)
def restore_thread_exception_hook():
    previous = threading.excepthook
    try:
        yield
    finally:
        threading.excepthook = previous


def test_self_test_reports_resources_qt_and_webp(source_pet_ids):
    report = run_self_test()
    assert report["ok"] is True
    assert report["atlas"] == {"width": 1536, "height": 2288, "frames": 74}
    assert report["pets"] == source_pet_ids
    assert report["webp_plugin"] is True
    assert report["qt"]


def test_cli_modes_are_mutually_exclusive():
    assert parse_args(["--startup"]).startup
    assert parse_args(["--self-test"]).self_test
    assert parse_args(["--quit-existing"]).quit_existing
    with pytest.raises(SystemExit):
        parse_args(["--self-test", "--quit-existing"])


def test_internal_qa_window_cli_mode_is_hidden_and_exclusive(capsys):
    args = parse_args(["--qa-window"])

    assert args.qa_window is True
    assert not args.startup
    with pytest.raises(SystemExit):
        parse_args(["--qa-window", "--startup"])
    with pytest.raises(SystemExit):
        parse_args(["--help"])
    assert "--qa-window" not in capsys.readouterr().out


def test_rotating_logging_and_exception_cleanup(tmp_path, qapp, monkeypatch):
    logger = configure_logging(tmp_path)
    assert configure_logging(tmp_path) is logger
    handler = next(
        item
        for item in logger.handlers
        if getattr(item, "baseFilename", "") == str((tmp_path / "DesktopCompanion.log").resolve())
    )
    assert handler.maxBytes == 1_048_576
    assert handler.backupCount == 3

    events = []

    class CleanupTarget:
        def stop(self):
            events.append("stop")

        def hide(self):
            events.append("hide")

    previous = sys.excepthook
    try:
        installed = install_exception_hook(
            logger,
            hook_supplier=CleanupTarget,
            tray_supplier=CleanupTarget,
        )
        error = RuntimeError("boom")
        installed(RuntimeError, error, error.__traceback__)
        qapp.processEvents()
    finally:
        sys.excepthook = previous
    assert events == ["stop", "hide"]
    handler.flush()
    assert "Unhandled application exception" in (tmp_path / "DesktopCompanion.log").read_text(
        encoding="utf-8"
    )


def test_main_successful_composition_cleans_runtime(qapp, tmp_path, monkeypatch):
    guard = GuardSpy()
    store = MemorySettingsStore()
    hooks = []
    trays = []

    def hook_factory(hit_test, *, enabled=True):
        hook = FakeHook(hit_test, enabled=enabled)
        hooks.append(hook)
        return hook

    def tray_factory(window, menu):
        tray = FakeTray(window, menu)
        trays.append(tray)
        return tray

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    previous = sys.excepthook
    try:
        result = main(
            ["--startup"],
            qapp=qapp,
            guard_factory=lambda: guard,
            catalog_factory=_catalog,
            settings_store_factory=lambda: store,
            startup_manager_factory=FakeStartup,
            hook_factory=hook_factory,
            tray_factory=tray_factory,
            run_event_loop=False,
        )
    finally:
        sys.excepthook = previous

    assert result == 0
    assert guard.closed
    assert hooks[0].started and hooks[0].stopped
    assert trays[0].shown and trays[0].hidden
    assert store.saved


@pytest.mark.parametrize(
    ("argv", "expected_qa_window"),
    [([], False), (["--qa-window"], True)],
)
def test_main_passes_only_explicit_qa_window_mode_to_controller(
    qapp, tmp_path, monkeypatch, argv, expected_qa_window
):
    captured = []

    class CapturingController:
        def __init__(self, *args, qa_window, **kwargs):
            captured.append(qa_window)
            self.hook = FakeHook(lambda: False)
            self.tray = FakeTray(None, None)

        def handle_ipc_command(self, command):
            pass

        def start(self, *, startup=False):
            pass

        def shutdown(self):
            pass

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(
        "shiyi_desktop_pet.app.DesktopPetApplication", CapturingController
    )
    previous = sys.excepthook
    try:
        result = main(
            argv,
            qapp=qapp,
            guard_factory=GuardSpy,
            settings_store_factory=MemorySettingsStore,
            startup_manager_factory=FakeStartup,
            critical_error=lambda title, message: None,
            run_event_loop=False,
        )
    finally:
        sys.excepthook = previous

    assert result == 0
    assert captured == [expected_qa_window]


def test_main_closes_guard_even_when_controller_shutdown_raises(
    qapp, tmp_path, monkeypatch
):
    guard = GuardSpy()

    class FailingController:
        def __init__(self, *args, **kwargs):
            self.hook = FakeHook(lambda: False)
            self.tray = FakeTray(None, None)
            self.shutdown_calls = 0

        def handle_ipc_command(self, command):
            pass

        def start(self, *, startup=False):
            pass

        def shutdown(self):
            self.shutdown_calls += 1
            raise RuntimeError("shutdown failed")

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(
        "shiyi_desktop_pet.app.DesktopPetApplication", FailingController
    )
    previous = sys.excepthook
    try:
        with pytest.raises(RuntimeError, match="shutdown failed"):
            main(
                [],
                qapp=qapp,
                guard_factory=lambda: guard,
                settings_store_factory=MemorySettingsStore,
                startup_manager_factory=FakeStartup,
                run_event_loop=False,
            )
    finally:
        sys.excepthook = previous

    assert guard.close_calls == 1


def test_self_test_failure_and_owner_quit_cli_paths(qapp):
    chunks = []
    assert main(
        ["--self-test"],
        qapp=qapp,
        catalog_factory=lambda: (_ for _ in ()).throw(ValueError("missing")),
        stdout_writer=chunks.append,
        run_event_loop=False,
    ) == 1
    assert json.loads("".join(chunks))["ok"] is False

    guard = GuardSpy(acquired=True)
    assert main(
        ["--quit-existing"],
        qapp=qapp,
        guard_factory=lambda: guard,
        run_event_loop=False,
    ) == 0
    assert guard.closed


def test_stdout_writer_uses_python_stream(monkeypatch):
    stream = StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    _write_stdout("{\"ok\":true}\n")
    assert stream.getvalue() == "{\"ok\":true}\n"


def test_stdout_writer_does_not_crash_a_windowed_process_with_a_broken_stream(monkeypatch):
    class BrokenStream:
        def write(self, text):
            del text
            raise OSError(22, "Invalid argument")

        def flush(self):
            raise OSError(22, "Invalid argument")

    monkeypatch.setattr(sys, "stdout", BrokenStream())
    _write_stdout("{\"ok\":true}\n")


def test_atlas_failure_releases_instance_guard_and_returns_nonzero(
    qapp, tmp_path, monkeypatch
):
    guard = GuardSpy()
    dialogs = []
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    result = main(
        [],
        qapp=qapp,
        guard_factory=lambda: guard,
        catalog_factory=lambda: (_ for _ in ()).throw(ValueError("bad atlas")),
        settings_store_factory=lambda: MemorySettingsStore(),
        startup_manager_factory=FakeStartup,
        critical_error=lambda title, message: dialogs.append((title, message)),
        run_event_loop=False,
    )

    assert result != 0
    assert guard.closed
    assert dialogs and "bad atlas" in dialogs[0][1]
    assert not any(widget.isVisible() for widget in qapp.topLevelWidgets())


def test_atlas_failure_still_releases_guard_when_dialog_fails(
    qapp, tmp_path, monkeypatch
):
    guard = GuardSpy()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    result = main(
        [],
        qapp=qapp,
        guard_factory=lambda: guard,
        catalog_factory=lambda: (_ for _ in ()).throw(ValueError("bad atlas")),
        settings_store_factory=lambda: MemorySettingsStore(),
        startup_manager_factory=FakeStartup,
        critical_error=lambda title, message: (_ for _ in ()).throw(
            RuntimeError("dialog unavailable")
        ),
        run_event_loop=False,
    )

    assert result == 1
    assert guard.closed


def test_duplicate_exits_without_building_runtime(qapp):
    duplicate = GuardSpy(acquired=False)
    assert main(
        [], qapp=qapp, guard_factory=lambda: duplicate, run_event_loop=False
    ) == 0
    assert duplicate.commands == ["activate"]


@pytest.mark.parametrize(("delivered", "released", "exit_code"), [
    (False, False, 2), (True, False, 3), (True, True, 0),
])
def test_quit_existing_reports_delivery_failure_and_waits_for_release(qapp, delivered, released, exit_code):
    class QuitGuard(GuardSpy):
        last_delivery_succeeded = delivered
        waits = []

        def wait_for_release(self, *, timeout_sec):
            self.waits.append(timeout_sec)
            return released

    quitter = QuitGuard(acquired=False)
    assert main(
        ["--quit-existing"],
        qapp=qapp,
        guard_factory=lambda: quitter,
        run_event_loop=False,
    ) == exit_code
    assert quitter.commands == ["quit"]
    assert quitter.waits == ([8.0] if delivered else [])
    assert quitter.close_calls == 1


def test_release_wait_closes_every_mutex_probe(monkeypatch):
    probes = []

    class Mutex:
        def __init__(self, name):
            self.already_exists = not probes
            self.closed = False
            probes.append(self)

        def close(self):
            self.closed = True

    guard = SingleInstanceGuard(mutex_factory=Mutex)
    monkeypatch.setattr(guard, "_wait_with_events", lambda ms: None)
    assert guard.wait_for_release()
    assert len(probes) == 2
    assert all(mutex.closed for mutex in probes)


def test_self_test_cli_writes_one_json_object(qapp):
    chunks = []
    result = main(
        ["--self-test"], qapp=qapp, stdout_writer=chunks.append, run_event_loop=False
    )
    assert result == 0
    assert json.loads("".join(chunks))["ok"] is True
