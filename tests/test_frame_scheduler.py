from threading import Event, get_ident
from types import SimpleNamespace
import sys

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt

from shiyi_desktop_pet import frame_scheduler
from shiyi_desktop_pet.frame_scheduler import FrameScheduler
from shiyi_desktop_pet.wander_motion import motion_delay_ms


@pytest.fixture
def scheduled(qapp):
    now = [120_950_000]
    owner = QObject()
    scheduler = FrameScheduler(owner, now_ns=lambda: now[0])
    scheduler._try_native = False
    try:
        yield now, scheduler, owner
    finally:
        scheduler.close()


def test_preserve_integer_pose_deadline_and_injected_clock_offset(scheduled):
    now, scheduler, owner = scheduled
    timer = scheduler.timer(owner)
    timer.start_at_ms(137, 120)
    assert scheduler._alarms[timer].deadline_ns == 137_000_000
    assert timer.interval() == timer.remainingTime() == 17
    now[0] = 136_999_999
    scheduler._dispatch()
    assert timer.isActive() and timer.remainingTime() == 1
    now[0] += 1
    scheduler._dispatch()
    assert not timer.isActive() and timer.remainingTime() == -1
    timer.start_at_ms(10_101, 10_100, minimum_delay=4)
    assert scheduler._alarms[timer].deadline_ns == now[0] + 4_000_000
    assert timer.isSingleShot() and timer.timerType() == Qt.TimerType.PreciseTimer


def test_earliest_due_once_cancel_rearm_same_deadline_and_shutdown(scheduled):
    now, scheduler, owner = scheduled
    first, second, cancelled = (scheduler.timer(owner) for _ in range(3))
    seen = []

    def earlier():
        assert not first.isActive()
        seen.append("first")
        second.start(0)
        cancelled.stop()
        first.start(1)

    first.timeout.connect(earlier)
    second.timeout.connect(lambda: seen.append("second"))
    cancelled.timeout.connect(lambda: seen.append("cancelled"))
    second.start(100)
    cancelled.start(50)
    first.start(10)
    now[0] += 100_000_000
    scheduler._dispatch()
    assert seen == ["first"]
    scheduler._dispatch()
    assert seen == ["first", "second"]
    scheduler.close()
    first.start(0)
    scheduler._dispatch()
    assert not first.isActive() and not scheduler._fallback.isActive()
    assert seen == ["first", "second"]


def test_destroyed_pet_removes_its_deadline(scheduled):
    _, scheduler, _ = scheduled
    pet = QObject()
    timer = scheduler.timer(pet)
    timer.start(5000)
    pet.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not scheduler._alarms
    assert not scheduler._fallback.isActive()


def test_late_primary_wake_does_not_repeat_or_steal_a_rearmed_pose(scheduled):
    now, scheduler, owner = scheduled
    deadlines = []
    consumed = []
    scheduler._try_native = True
    scheduler._native = SimpleNamespace(
        error=None, set_deadline=deadlines.append, consume=lambda: consumed.append(True), close=lambda: None,
    )
    a, b = scheduler.timer(owner), scheduler.timer(owner)
    seen = []

    def on_first():
        seen.append("first")
        b.stop()
        a.start(37)

    a.timeout.connect(on_first)
    b.timeout.connect(lambda: seen.append("second"))
    b.start(20)
    a.start(10)
    assert deadlines[-1] == now[0] + 10_000_000
    assert scheduler._fallback.isActive() and scheduler._fallback.interval() == 12
    now[0] += 12_000_000
    scheduler._fallback.timeout.emit()
    assert seen == ["first"] and a.remainingTime() == 37
    assert not consumed  # The outstanding worker message still covers the next alarm.
    scheduler._wake.emit()
    QCoreApplication.processEvents()
    assert consumed == [True]
    assert seen == ["first"] and a.remainingTime() == 37 and not b.isActive()
    a.stop()
    assert not scheduler._fallback.isActive() and deadlines[-1] is None
    scheduler._wake.emit()
    QCoreApplication.processEvents()
    assert seen == ["first"] and not scheduler._fallback.isActive()


def test_gui_can_deliver_while_the_native_wait_thread_is_delayed(qapp, qtbot, monkeypatch):
    waiting, release, retired = Event(), Event(), Event()

    class DelayedWait:
        def wait(self, _delay):
            waiting.set()
            release.wait(10)

        def changed(self):
            pass

        def cancel(self):
            pass

        def close(self):
            retired.set()

    monkeypatch.setattr(frame_scheduler, "_WindowsTimer", DelayedWait)
    scheduler = FrameScheduler()
    scheduler._try_native = True
    owner = QObject()
    timer = scheduler.timer(owner)
    shown = []
    timer.timeout.connect(lambda: shown.append(scheduler.now_ns()))
    try:
        timer.start(5000)
        assert waiting.wait(3)
        timer.start(10)
        planned = scheduler._alarms[timer].deadline_ns
        qtbot.waitUntil(lambda: bool(shown), timeout=3000)
        assert scheduler.backend == "waitable" and not timer.isActive()
        assert shown[0] >= planned and not scheduler._fallback.isActive()
        release.set()
        scheduler.close()
        QCoreApplication.processEvents()
        assert len(shown) == 1 and retired.is_set()
    finally:
        release.set()
        scheduler.close()


def test_native_and_guard_shutdown_disarm_together(scheduled):
    _, scheduler, owner = scheduled
    closed = []
    scheduler._try_native = True
    scheduler._native = SimpleNamespace(
        error=None, set_deadline=lambda _t: None, consume=lambda: None, close=lambda: closed.append(True),
    )
    timer = scheduler.timer(owner)
    timer.start(29)
    assert scheduler._fallback.isActive()
    scheduler.close()
    assert closed == [True] and not timer.isActive() and not scheduler._fallback.isActive()
    scheduler._fallback.timeout.emit()
    assert not scheduler._fallback.isActive()


def test_native_backup_does_not_overflow_qt_at_maximum_interval(scheduled):
    _, scheduler, owner = scheduled
    scheduler._try_native = True
    scheduler._native = SimpleNamespace(
        error=None, set_deadline=lambda _t: None, consume=lambda: None, close=lambda: None,
    )
    timer = scheduler.timer(owner)
    maximum = (1 << 31) - 1
    timer.start(maximum)
    assert timer.isActive() and timer.remainingTime() == maximum
    assert scheduler._fallback.interval() == maximum
    timer.stop()
    assert not scheduler._fallback.isActive()


def test_fallback_on_unavailable_native_timer(qapp, qtbot, monkeypatch):
    def unavailable():
        raise OSError("timer unavailable")

    monkeypatch.setattr(frame_scheduler, "_WindowsTimer", unavailable)
    scheduler = FrameScheduler()
    scheduler._try_native = True
    try:
        timer = scheduler.timer(scheduler)
        with qtbot.waitSignal(timer.timeout, timeout=1000):
            timer.start(2)
        assert scheduler.backend == "qt"
        assert scheduler._fallback.timerType() == Qt.TimerType.PreciseTimer
    finally:
        scheduler.close()


def test_failed_rearm_retires_worker_and_keeps_deadline(qapp, qtbot, monkeypatch):
    retired = Event()

    class FailedEvent:
        def cancel(self):
            pass

        def wait(self, delay):
            retired.wait(0.005)

        def changed(self):
            raise OSError("failed SetEvent")

        def close(self):
            retired.set()

    monkeypatch.setattr(frame_scheduler, "_WindowsTimer", FailedEvent)
    scheduler = FrameScheduler()
    scheduler._try_native = True
    try:
        timer = scheduler.timer(scheduler)
        timer.start(5000)
        with qtbot.waitSignal(timer.timeout, timeout=1000):
            timer.start(1)
        assert retired.is_set() and scheduler.backend == "qt"
    finally:
        scheduler.close()


def test_error_on_wait_releases_native_handles_and_services_future_alarms(qapp, qtbot, monkeypatch):
    closed = Event()

    class FailedWait:
        def cancel(self):
            pass

        def wait(self, delay):
            raise OSError("failed WaitForMultipleObjects")

        def changed(self):
            pass

        def close(self):
            closed.set()

    monkeypatch.setattr(frame_scheduler, "_WindowsTimer", FailedWait)
    scheduler = FrameScheduler()
    scheduler._try_native = True
    try:
        timer = scheduler.timer(scheduler)
        with qtbot.waitSignal(timer.timeout, timeout=1000):
            timer.start(20)
        assert closed.is_set() and scheduler.backend == "qt"
        with qtbot.waitSignal(timer.timeout, timeout=1000):
            timer.start(1)
    finally:
        scheduler.close()


def test_native_idle_has_no_periodic_wait_or_gui_wake(monkeypatch):
    sleeping = Event()
    waiting = Event()
    changed = Event()
    notified = Event()
    waits = []

    class RecordingTimer:
        def cancel(self):
            sleeping.set()

        def wait(self, delay):
            waits.append(delay)
            waiting.set()
            changed.wait(1)
            changed.clear()

        def changed(self):
            changed.set()

        def close(self):
            pass

    monkeypatch.setattr(frame_scheduler, "_WindowsTimer", RecordingTimer)
    worker = frame_scheduler._NativeWake(lambda: 0, notified.set)
    try:
        assert sleeping.wait(1)
        assert not waits
        sleeping.clear()
        worker.set_deadline(500_000_000)
        assert waiting.wait(1)
        worker.set_deadline(None)
        assert sleeping.wait(1) and waits == [500_000_000]
        assert not notified.is_set()
    finally:
        worker.close()
    assert not worker._thread.is_alive()


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows integration")
def test_native_coalesces_while_gui_blocked_then_rearms_and_cancels(qapp, qtbot):
    owner = QObject()
    scheduler = FrameScheduler(owner)
    first, second = scheduler.timer(owner), scheduler.timer(owner)
    posted = Event()
    posts = []
    callbacks = []
    gui = get_ident()

    def queued():
        posts.append(get_ident())
        posted.set()

    scheduler._wake.connect(queued, Qt.ConnectionType.DirectConnection)
    first.timeout.connect(lambda: callbacks.append(("first", get_ident())))
    second.timeout.connect(lambda: callbacks.append(("second", get_ident())))
    try:
        first.start(5000)
        if scheduler.backend != "waitable":
            pytest.skip("high resolution waitable timers not supported on this Windows release")
        worker = scheduler._native._thread
        second.start(1)
        assert posted.wait(1.0)
        # Keep the Qt event loop blocked. Repeated work can only modify the
        # pending GUI dispatch, even with a zero interval.
        for _ in range(50):
            first.start(0)
        second.stop()
        assert len(posts) == 1 and posts[0] != gui and not callbacks
        qtbot.waitUntil(lambda: bool(callbacks), timeout=1000)
        assert callbacks == [("first", gui)]
        # Let the worker post before pumping Qt. Otherwise its backup timer
        # can legitimately deliver the frame before the posting thread runs.
        posted.clear()
        second.start(3)
        assert posted.wait(1.0)
        assert len(posts) == 2 and posts[1] == posts[0]
        assert callbacks == [("first", gui)]
        qtbot.waitUntil(lambda: len(callbacks) == 2, timeout=1000)
        assert callbacks == [("first", gui), ("second", gui)] and len(posts) == 2
        first.start(5000)
    finally:
        scheduler.close()
    assert not worker.is_alive()
    assert not first.isActive() and not second.isActive()


@pytest.mark.parametrize("refresh", [0, float("nan"), float("inf")])
def test_motion_without_valid_screen_has_legacy_pacing(refresh):
    screen = SimpleNamespace(refreshRate=lambda: refresh)
    app = SimpleNamespace(window=SimpleNamespace(screen=lambda: screen))
    assert [motion_delay_ms(app, 0, t, 42 - t) for t in (0, 16, 32)] == [16, 16, 10]


def test_motion_sample_clock_preserves_deadlines_across_late_pose_and_screen_switch():
    refresh = [160.0]
    screen = SimpleNamespace(refreshRate=lambda: refresh[0])
    app = SimpleNamespace(window=SimpleNamespace(screen=lambda: screen))
    start = 18_750
    elapsed, wakes = 0, []
    while elapsed < 42:
        elapsed += motion_delay_ms(app, start, start + elapsed, 42 - elapsed)
        wakes.append(elapsed)
    assert wakes == [6, 13, 19, 25, 31, 38, 42]
    assert motion_delay_ms(app, start, start + 42, 42) == 2
    assert motion_delay_ms(app, start, start + 96, 30) == 4
    refresh[0] = 120
    assert motion_delay_ms(app, start, start + 100, 30) == 8
    refresh[0] = 360
    assert motion_delay_ms(app, start, start, 30) == 6


def test_authored_sixty_hz_pattern_does_not_double_wake_for_one_ms_rounding():
    screen = SimpleNamespace(refreshRate=lambda: 60.0)
    app = SimpleNamespace(window=SimpleNamespace(screen=lambda: screen))
    assert [motion_delay_ms(app, 0, t, delay) for t, delay in ((0, 17), (17, 17), (34, 16))] == [17, 17, 16]
    assert motion_delay_ms(app, 0, 16, 17) == 17


def test_power_experiment_restores_prior_masks_on_exception(monkeypatch):
    from ctypes import wintypes
    from tools import benchmark_real_load as benchmark

    writes = []

    def query(process, kind, address, size):
        assert process == 2**40 and kind == 4
        assert size == benchmark.ctypes.sizeof(benchmark._PowerState)
        address._obj.control, address._obj.state = writes[-1] if writes else (1, 1)
        return True

    def write(process, kind, address, size):
        assert process == 2**40 and kind == 4
        writes.append((address._obj.control, address._obj.state))
        return True

    kernel = SimpleNamespace(GetCurrentProcess=lambda: 2**40, GetProcessInformation=query, SetProcessInformation=write)
    monkeypatch.setattr(benchmark.ctypes, "WinDLL", lambda *a, **kw: kernel, raising=False)
    with pytest.raises(RuntimeError, match="aborted"):
        with benchmark._power_exemption():
            assert writes == [(5, 0)]
            raise RuntimeError("aborted")
    assert writes == [(5, 0), (1, 1)]
    assert kernel.GetCurrentProcess.restype is wintypes.HANDLE
    assert write.argtypes[0] is wintypes.HANDLE and write.restype is wintypes.BOOL


def test_clock_comparison_rejects_focused_or_hidden_samples(qapp):
    from tools import benchmark_wide_pacing as benchmark

    foreground = [True]
    sampler = SimpleNamespace(visible_unfocused=lambda window: foreground[0] and window.isVisible())
    visible = SimpleNamespace(isVisible=lambda: True)
    hidden = SimpleNamespace(isVisible=lambda: False)
    with benchmark._observe_exposure(sampler, (visible,)):
        pass
    with pytest.raises(benchmark.Inconclusive, match="exposed"):
        with benchmark._observe_exposure(sampler, (visible, hidden)):
            pytest.fail("Measurement must not start while a window is hidden")
    with pytest.raises(benchmark.Inconclusive, match="gained focus"):
        with benchmark._observe_exposure(sampler, (visible,)):
            foreground[0] = False


def test_load_diagnostics_query_the_action_cap_on_new_and_legacy_clocks():
    from tools import benchmark_wide_pacing as benchmark

    pet = SimpleNamespace(catalog=SimpleNamespace(), _cap_to_native=lambda: False)
    assert not benchmark._native_cap(pet, "reincarnationLight")
    pet.catalog.caps_strip_surface = lambda *a: True
    pet._cap_to_native = lambda action: action == "reincarnationLight"
    assert benchmark._native_cap(pet, "reincarnationLight")
    assert not benchmark._native_cap(pet, "idle")


def test_nested_event_loop_in_timer_callback_does_not_stall_other_timers(qapp, qtbot):
    from PySide6.QtCore import QEventLoop, QTimer as QtTimer

    scheduler = FrameScheduler()
    try:
        t_first = scheduler.timer(scheduler)
        t_second = scheduler.timer(scheduler)
        events: list[str] = []

        def on_first():
            events.append("first_enter")
            # Re-arming self during nested loop must NOT re-enter first before it returns.
            t_first.start(5)
            loop = QEventLoop()
            QtTimer.singleShot(80, loop.quit)
            loop.exec()
            events.append("first_exit")

        def on_second():
            events.append("second")

        t_first.timeout.connect(on_first)
        t_second.timeout.connect(on_second)
        t_first.start(10)
        t_second.start(25)

        qtbot.waitUntil(lambda: "first_exit" in events, timeout=2000)
        assert "second" in events
        assert events.index("first_enter") < events.index("second") < events.index("first_exit")
        # After first exits, its self-rearmed timer fires cleanly.
        assert events.count("first_enter") == 1
    finally:
        scheduler.close()

