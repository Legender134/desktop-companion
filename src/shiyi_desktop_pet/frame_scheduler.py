"""One monotonic wake source for all visible pets on the Qt GUI thread."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import logging
import sys
from threading import Condition, Thread
from time import perf_counter_ns
from weakref import ref

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot
from shiboken6 import isValid


_LOG = logging.getLogger(__name__)
_NS_PER_MS = 1_000_000
_BACKUP_DELAY_MS = 2
_MAX_QT_INTERVAL_MS = (1 << 31) - 1


class _WindowsTimer:
    """Auto-reset event (index 0) takes precedence over a simultaneous expiry."""

    def __init__(self) -> None:
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = wintypes.HANDLE
        dword = wintypes.DWORD
        boolean = wintypes.BOOL
        opaque = ctypes.c_void_p

        def bind(name, result, *args):
            function = getattr(api, name)
            function.argtypes = args
            function.restype = result
            return function

        create_timer = bind("CreateWaitableTimerExW", handle, opaque, wintypes.LPCWSTR, dword, dword)
        create_event = bind("CreateEventW", handle, opaque, boolean, boolean, wintypes.LPCWSTR)
        self._arm = bind("SetWaitableTimer", boolean, handle, ctypes.POINTER(ctypes.c_int64),
                         wintypes.LONG, opaque, opaque, boolean)
        self._cancel = bind("CancelWaitableTimer", boolean, handle)
        self._signal = bind("SetEvent", boolean, handle)
        self._wait = bind("WaitForMultipleObjects", dword, dword, ctypes.POINTER(handle), boolean, dword)
        self._close = bind("CloseHandle", boolean, handle)
        # CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, SYNCHRONIZE | TIMER_MODIFY_STATE
        self._timer = create_timer(None, None, 0x2, 0x00100002)
        if not self._timer:
            raise ctypes.WinError(ctypes.get_last_error())
        self._event = create_event(None, False, False, None)
        if not self._event:
            error = ctypes.WinError(ctypes.get_last_error())
            self._close(self._timer)
            raise error
        self._handles = (handle * 2)(self._event, self._timer)

    def changed(self) -> None:
        if not self._signal(self._event):
            raise ctypes.WinError(ctypes.get_last_error())

    def cancel(self) -> None:
        if not self._cancel(self._timer):
            raise ctypes.WinError(ctypes.get_last_error())

    def wait(self, delay_ns: int) -> None:
        # Relative FILETIME is negative, in 100 ns units. Never round early.
        due = ctypes.c_int64(-max(1, (delay_ns + 99) // 100))
        if not self._arm(self._timer, ctypes.byref(due), 0, None, None, False):
            raise ctypes.WinError(ctypes.get_last_error())
        # Normally SetEvent wakes this wait immediately. A bounded kernel wait
        # also lets a failed SetEvent retire the thread without closing handles
        # that WaitForMultipleObjects might still be using.
        result = self._wait(2, self._handles, False, 500)
        if result not in (0, 1, 0x102):  # WAIT_TIMEOUT
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        self._close(self._timer)
        self._close(self._event)


class _NativeWake:
    """The wait thread sees one deadline. It never owns a pet or runs its code."""

    def __init__(self, now_ns: Callable[[], int], notify: Callable[[], None]) -> None:
        self._clock = now_ns
        self._notify = notify
        self._lock = Condition()
        self._deadline: int | None = None
        self._pending = False
        self._closed = False
        self.error: OSError | None = None
        self._timer = _WindowsTimer()
        self._thread = Thread(target=self._run, name="PetFrameWake", daemon=True)
        try:
            self._thread.start()
        except RuntimeError:
            self._timer.close()
            raise

    def set_deadline(self, deadline: int | None) -> None:
        with self._lock:
            # The queued GUI wake always consults the latest schedules. Until
            # then no second message, even for an earlier deadline, is useful.
            if self._closed or self._pending or deadline == self._deadline:
                return
            idle = self._deadline is None
            self._deadline = deadline
            if idle:
                self._lock.notify()
            else:
                self._timer.changed()

    def consume(self) -> None:
        with self._lock:
            self._pending = False

    def _run(self) -> None:
        try:
            while True:
                with self._lock:
                    if not self._closed and self._deadline is None:
                        # No playback or a wake already queued. Stay asleep
                        # indefinitely, including when all windows are hidden.
                        self._timer.cancel()
                        self._lock.wait_for(lambda: self._closed or self._deadline is not None)
                    if self._closed:
                        return
                    delay = self._deadline - self._clock()
                    if delay <= 0:
                        self._deadline = None
                        self._pending = True
                if delay <= 0:
                    self._notify()
                else:
                    self._timer.wait(delay)
        except OSError as error:
            with self._lock:
                self.error = error
                self._closed = True
                notify = not self._pending
            if notify:
                self._notify()
        finally:
            self._timer.close()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._lock.notify()
                try:
                    self._timer.changed()
                except OSError:
                    _LOG.warning("Could not signal frame timer shutdown", exc_info=True)
        self._thread.join(timeout=0.75)
        if self._thread.is_alive():
            _LOG.warning("Windows frame timer is still retiring")


@dataclass(frozen=True)
class _Alarm:
    deadline_ns: int


class _FrameTimer(QTimer):
    """Keep the per-pet single-shot Qt contract, with no per-pet native timer."""

    def __init__(self, scheduler: FrameScheduler, parent: QObject) -> None:
        super().__init__(parent)
        self._scheduler = scheduler
        self.setSingleShot(True)
        self.setTimerType(Qt.TimerType.PreciseTimer)
        reference = ref(self)
        self.destroyed.connect(lambda: scheduler._remove(reference()))

    def start(self, msec: int | None = None) -> None:
        if msec is not None:
            self.setInterval(msec)
        self._scheduler._schedule(self, self._scheduler.now_ns() + self.interval() * _NS_PER_MS)

    def start_at_ms(self, deadline_ms: int, now_ms: int, *, minimum_delay: int = 1) -> None:
        """Map an injectable integer timeline onto the shared monotonic clock."""
        delay = max(minimum_delay, deadline_ms - now_ms)
        self.setInterval(delay)
        current = self._scheduler.now_ns()
        # Use the original boundary, including when reading the two clocks
        # straddled a millisecond. Injected timelines can have a different epoch.
        if 0 <= current // _NS_PER_MS - now_ms <= 1 and deadline_ms - now_ms >= minimum_delay:
            deadline_ns = deadline_ms * _NS_PER_MS
        else:
            deadline_ns = current + delay * _NS_PER_MS
        self._scheduler._schedule(self, deadline_ns)

    def stop(self) -> None:
        self._scheduler._remove(self)

    def isActive(self) -> bool:
        return self in self._scheduler._alarms

    def remainingTime(self) -> int:
        alarm = self._scheduler._alarms.get(self)
        if alarm is None:
            return -1
        return max(0, _ceil_ms(alarm.deadline_ns - self._scheduler.now_ns()))


def _ceil_ms(delta_ns: int) -> int:
    return (delta_ns + _NS_PER_MS - 1) // _NS_PER_MS


class FrameScheduler(QObject):
    """Dispatch each due pet at most once, even after a stalled GUI thread."""

    _wake = Signal()

    def __init__(self, parent: QObject | None = None, *, now_ns: Callable[[], int] = perf_counter_ns) -> None:
        super().__init__(parent)
        self.now_ns = now_ns
        self._alarms: dict[_FrameTimer, _Alarm] = {}
        self._active_timers: set[_FrameTimer] = set()
        self._closed = False
        self._fallback = QTimer(self)
        self._fallback.setSingleShot(True)
        self._fallback.setTimerType(Qt.TimerType.PreciseTimer)
        self._fallback.timeout.connect(self._dispatch)
        self._wake.connect(self._native_ready, Qt.ConnectionType.QueuedConnection)
        self._native: _NativeWake | None = None
        self._try_native = sys.platform == "win32"
        if parent is not None:
            parent.destroyed.connect(self.close)

    @property
    def backend(self) -> str:
        return "waitable" if self._native is not None else "qt"

    def timer(self, parent: QObject) -> _FrameTimer:
        return _FrameTimer(self, parent)

    def _schedule(self, timer: _FrameTimer, deadline_ns: int) -> None:
        if self._closed:
            return
        self._alarms[timer] = _Alarm(deadline_ns)
        self._arm()

    def _remove(self, timer: _FrameTimer | None) -> None:
        if timer is not None and self._alarms.pop(timer, None) is not None:
            self._arm()

    def _arm(self) -> None:
        if self._closed:
            return
        deadline = min(
            (alarm.deadline_ns for timer, alarm in self._alarms.items() if timer not in self._active_timers),
            default=None,
        )
        backup_delay = 0
        if self._try_native:
            try:
                if self._native is None:
                    self._native = _NativeWake(self.now_ns, self._wake.emit)
                if self._native.error is not None:
                    raise self._native.error
                self._native.set_deadline(deadline)
                # If the wait thread is starved, Qt can still reach the same
                # alarm table. A late queued wake rechecks current deadlines.
                backup_delay = _BACKUP_DELAY_MS
            except (AttributeError, OSError, RuntimeError):
                _LOG.warning("Could not use Windows frame timer, using Qt", exc_info=True)
                self._try_native = False
                if self._native is not None:
                    self._native.close()
                    self._native = None
        if deadline is None:
            self._fallback.stop()
        else:
            delay = _ceil_ms(deadline - self.now_ns()) + backup_delay
            self._fallback.start(min(_MAX_QT_INTERVAL_MS, max(0, delay)))

    @Slot()
    def _native_ready(self) -> None:
        # Only this message consumes the pending wake. The Qt backup can win
        # while the worker is still posting it or the message is queued.
        if self._native is not None:
            self._native.consume()
        self._dispatch()

    @Slot()
    def _dispatch(self) -> None:
        if self._closed:
            return
        try:
            now = self.now_ns()
            due = [
                (timer, alarm)
                for timer, alarm in self._alarms.items()
                if alarm.deadline_ns <= now and timer not in self._active_timers
            ]
            for timer, alarm in sorted(due, key=lambda entry: entry[1].deadline_ns):
                if self._closed:
                    break
                # A previous callback might have cancelled or even re-armed
                # another timer for the same timestamp. Do not steal that wake.
                if self._alarms.get(timer) is alarm and timer not in self._active_timers:
                    del self._alarms[timer]
                    if isValid(timer):
                        self._active_timers.add(timer)
                        # Arm remaining alarms before invoking the callback so a
                        # nested Qt event loop still delivers other pets' frames.
                        self._arm()
                        try:
                            timer.timeout.emit()
                        finally:
                            self._active_timers.discard(timer)
        finally:
            self._arm()

    @Slot()
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._alarms.clear()
        self._fallback.stop()
        if self._native is not None:
            self._native.close()
            self._native = None
