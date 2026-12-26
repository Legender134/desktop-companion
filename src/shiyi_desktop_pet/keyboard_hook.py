from __future__ import annotations

import ctypes
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum, auto
from typing import Protocol

from PySide6.QtCore import QObject, Qt, Signal, Slot

from .constants import KEY_TO_ACTION
from .instance_router import DigitIntent, InputSnapshot


WH_KEYBOARD_LL = 13
WM_QUIT = 0x0012
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
PM_NOREMOVE = 0x0000
PM_REMOVE = 0x0001
QS_ALLINPUT = 0x04FF
MWMO_INPUTAVAILABLE = 0x0004

_KEYDOWN_MESSAGES = frozenset((WM_KEYDOWN, WM_SYSKEYDOWN))
_KEYUP_MESSAGES = frozenset((WM_KEYUP, WM_SYSKEYUP))
_SIDED_MODIFIER_KEYS = (0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C)
_MODIFIER_KEYS = frozenset((*_SIDED_MODIFIER_KEYS, 0x10, 0x11, 0x12))
_DIGIT_KEYS = (*range(0x30, 0x3A), *range(0x60, 0x6A))

# A keypad key can report a navigation virtual key if Shift or Num Lock changes
# while held. The scan code and extended flag distinguish it from the nav cluster.
_KEYPAD_NAV_KEYS = {
    0x2D: (0x52, 0),  # Insert
    0x23: (0x4F, 1),  # End
    0x28: (0x50, 2),  # Down
    0x22: (0x51, 3),  # Page Down
    0x25: (0x4B, 4),  # Left
    0x0C: (0x4C, 5),  # Clear
    0x27: (0x4D, 6),  # Right
    0x24: (0x47, 7),  # Home
    0x26: (0x48, 8),  # Up
    0x21: (0x49, 9),  # Page Up
}


@dataclass(frozen=True, slots=True)
class _DecodedKey:
    virtual_key: int
    pairing_key: int
    alt_down: bool = False

    @classmethod
    def from_native(cls, virtual_key: int, scan_code: int, flags: int) -> _DecodedKey:
        navigation = _KEYPAD_NAV_KEYS.get(virtual_key)
        pairing_key = virtual_key
        if navigation is not None and navigation[0] == scan_code and not (flags & 0x01):
            pairing_key = 0x60 + navigation[1]
        return cls(virtual_key, pairing_key, alt_down=bool(flags & 0x20))


@dataclass(frozen=True, slots=True)
class HookDecision:
    consume: bool
    digit: int | None = None


_PASS_THROUGH = HookDecision(consume=False)
_CONSUME_WITHOUT_EMIT = HookDecision(consume=True)


def _digit_for_virtual_key(vk_code: int) -> int | None:
    if 0x30 <= vk_code <= 0x39:
        return vk_code - 0x30
    if 0x60 <= vk_code <= 0x69:
        return vk_code - 0x60
    return None


class KeyboardDecisionEngine:
    """Track the consume decision made by every recognized physical press."""

    def __init__(
        self, held_modifiers: tuple[int, ...] = (), *, held_digits: tuple[int, ...] = (),
    ) -> None:
        # Their first press happened before installation, so repeats and releases pass through.
        self._down_keys: dict[int, bool] = dict.fromkeys(held_digits, False)
        self._modifiers = set(held_modifiers)

    def handle(
        self,
        vk_code: int,
        is_down: bool,
        enabled: bool,
        hovered: bool,
        *,
        alt_down: bool = False,
    ) -> HookDecision:
        if vk_code in _MODIFIER_KEYS:
            if is_down:
                self._modifiers.add(vk_code)
            else:
                self._modifiers.discard(vk_code)
            return _PASS_THROUGH

        digit = _digit_for_virtual_key(vk_code)
        if digit is None or digit not in KEY_TO_ACTION:
            return _PASS_THROUGH

        if is_down:
            if vk_code in self._down_keys:
                if self._down_keys[vk_code]:
                    return _CONSUME_WITHOUT_EMIT
                return _PASS_THROUGH

            consume = bool(enabled and hovered and not self.modifier_down and not alt_down)
            self._down_keys[vk_code] = consume
            if consume:
                return HookDecision(consume=True, digit=digit)
            return _PASS_THROUGH

        consume = self._down_keys.pop(vk_code, False)
        if consume:
            return _CONSUME_WITHOUT_EMIT
        return _PASS_THROUGH

    def is_down(self, vk_code: int) -> bool:
        return vk_code in self._down_keys

    @property
    def modifier_down(self) -> bool:
        return bool(self._modifiers)

    def mark_press_passed_through(self, vk_code: int) -> None:
        if vk_code in self._down_keys:
            self._down_keys[vk_code] = False


@dataclass(frozen=True, slots=True)
class _HookInputSnapshot:
    enabled: bool
    hover_hit_test: Callable[[], bool]
    routed_input: InputSnapshot | None = None


class HookLifecycleState(Enum):
    STOPPED = auto()
    STARTING = auto()
    RUNNING = auto()
    STOPPING = auto()
    FAILED = auto()


class KeyboardHookError(RuntimeError):
    """A sanitized hook failure that never contains keyboard event data."""


class _WorkerFailure(Exception):
    def __init__(self, public_message: str, cause: BaseException | None = None):
        super().__init__(public_message)
        self.public_message = public_message
        self.cause = cause


class _KeyboardBackend(Protocol):
    def prepare(self) -> int: ...

    def make_callback(self, target: Callable[[int, int, int], int]) -> object: ...

    def install(self, callback: object) -> object: ...

    def get_message(self) -> int: ...

    def post_quit(self, thread_id: int) -> bool: ...

    def unhook(self, handle: object) -> bool: ...

    def call_next(self, handle: object | None, code: int, message: int, data: int) -> int: ...

    def decode_key(self, data: int) -> _DecodedKey: ...
    def held_modifiers(self) -> tuple[int, ...]: ...
    def held_digits(self) -> tuple[int, ...]: ...

    def error(self, operation: str) -> BaseException: ...


if sys.platform == "win32":
    from ctypes import wintypes

    LRESULT = ctypes.c_ssize_t
    LPARAM = ctypes.c_ssize_t
    WPARAM = ctypes.c_size_t
    ULONG_PTR = ctypes.c_size_t

    class _KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = (
            ("vkCode", wintypes.DWORD),
            ("scanCode", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        )

    _LowLevelKeyboardProc = ctypes.WINFUNCTYPE(
        LRESULT,
        ctypes.c_int,
        WPARAM,
        LPARAM,
    )


class _WindowsKeyboardBackend:
    """Small typed Win32 surface, constructed only inside the hook worker."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("low-level keyboard hooks are available only on Windows")

        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._message = wintypes.MSG()

        self._set_windows_hook = self._user32.SetWindowsHookExW
        self._set_windows_hook.argtypes = (
            ctypes.c_int,
            _LowLevelKeyboardProc,
            ctypes.c_void_p,
            ctypes.c_ulong,
        )
        self._set_windows_hook.restype = ctypes.c_void_p

        self._unhook_windows_hook = self._user32.UnhookWindowsHookEx
        self._unhook_windows_hook.argtypes = (ctypes.c_void_p,)
        self._unhook_windows_hook.restype = ctypes.c_int

        self._call_next_hook = self._user32.CallNextHookEx
        self._call_next_hook.argtypes = (
            ctypes.c_void_p,
            ctypes.c_int,
            WPARAM,
            LPARAM,
        )
        self._call_next_hook.restype = LRESULT

        self._wait = self._user32.MsgWaitForMultipleObjectsEx
        self._wait.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
                               wintypes.DWORD, wintypes.DWORD, wintypes.DWORD)
        self._wait.restype = wintypes.DWORD
        self._create_event = self._kernel32.CreateEventW
        self._create_event.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
        self._create_event.restype = wintypes.HANDLE
        self._set_event = self._kernel32.SetEvent
        self._set_event.argtypes = (wintypes.HANDLE,)
        self._set_event.restype = wintypes.BOOL
        self._close_handle = self._kernel32.CloseHandle
        self._close_handle.argtypes = (wintypes.HANDLE,)
        self._close_handle.restype = wintypes.BOOL
        self._events = (wintypes.HANDLE * 1)()

        self._peek_message = self._user32.PeekMessageW
        self._peek_message.argtypes = (
            ctypes.POINTER(wintypes.MSG),
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
        )
        self._peek_message.restype = ctypes.c_int

        self._post_thread_message = self._user32.PostThreadMessageW
        self._post_thread_message.argtypes = (
            ctypes.c_ulong,
            ctypes.c_uint,
            WPARAM,
            LPARAM,
        )
        self._post_thread_message.restype = ctypes.c_int

        self._get_current_thread_id = self._kernel32.GetCurrentThreadId
        self._get_current_thread_id.restype = ctypes.c_ulong
        self._get_module_handle = self._kernel32.GetModuleHandleW
        self._get_module_handle.argtypes = (wintypes.LPCWSTR,)
        self._get_module_handle.restype = ctypes.c_void_p

        self._get_async_key_state = self._user32.GetAsyncKeyState
        self._get_async_key_state.argtypes = (ctypes.c_int,)
        self._get_async_key_state.restype = ctypes.c_short

    def prepare(self) -> int:
        thread_id = int(self._get_current_thread_id())
        self._events[0] = self._create_event(None, True, False, None)
        if not self._events[0]:
            raise self.error("CreateEventW")
        self._peek_message(
            ctypes.byref(self._message),
            None,
            0,
            0,
            PM_NOREMOVE,
        )
        return thread_id

    def make_callback(self, target: Callable[[int, int, int], int]) -> object:
        return _LowLevelKeyboardProc(target)

    def install(self, callback: object) -> object:
        return self._set_windows_hook(
            WH_KEYBOARD_LL,
            callback,
            self._get_module_handle(None),
            0,
        )

    def get_message(self) -> int:
        result = self._wait(1, self._events, 0xFFFFFFFF, QS_ALLINPUT, MWMO_INPUTAVAILABLE)
        if result != 1:
            return 0 if result == 0 else -1
        # Peek dispatches sent hook callbacks even when there is no posted
        # message. Never enter a second blocking wait without the stop event.
        if self._peek_message(ctypes.byref(self._message), None, 0, 0, PM_REMOVE):
            return int(self._message.message != WM_QUIT)
        return 1

    def signal_stop(self) -> bool:
        return bool(self._set_event(self._events[0]))

    def close_stop_event(self) -> None:
        if self._events[0]:
            self._close_handle(self._events[0])
            self._events[0] = None

    def post_quit(self, thread_id: int) -> bool:
        return bool(self._post_thread_message(thread_id, WM_QUIT, 0, 0))

    def unhook(self, handle: object) -> bool:
        return bool(self._unhook_windows_hook(handle))

    def call_next(
        self,
        handle: object | None,
        code: int,
        message: int,
        data: int,
    ) -> int:
        return int(self._call_next_hook(handle, code, message, data))

    def decode_key(self, data: int) -> _DecodedKey:
        event = ctypes.cast(data, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
        return _DecodedKey.from_native(event.vkCode, event.scanCode, event.flags)

    def held_modifiers(self) -> tuple[int, ...]:
        return tuple(vk for vk in _SIDED_MODIFIER_KEYS if self._get_async_key_state(vk) & 0x8000)

    def held_digits(self) -> tuple[int, ...]:
        return tuple(vk for vk in _DIGIT_KEYS if self._get_async_key_state(vk) & 0x8000)

    def error(self, operation: str) -> BaseException:
        return ctypes.WinError(ctypes.get_last_error())


class LowLevelKeyboardHook(QObject):
    """Coordinate a Windows keyboard hook through an auditable state machine."""

    digit_pressed = Signal(int)
    digit_intent_pressed = Signal(object)
    hook_failed = Signal(str)
    _digit_detected = Signal(int)
    _digit_intent_detected = Signal(object)
    _failure_detected = Signal(str)

    def __init__(
        self,
        hover_hit_test: Callable[[], bool],
        *,
        enabled: bool = True,
        parent: QObject | None = None,
        backend_factory: Callable[[], _KeyboardBackend] | None = None,
        thread_factory: Callable[..., threading.Thread] | None = None,
    ) -> None:
        super().__init__(parent)
        if not callable(hover_hit_test):
            raise TypeError("hover_hit_test must be callable")

        self._input_snapshot = _HookInputSnapshot(bool(enabled), hover_hit_test)
        self._backend_factory = backend_factory or _WindowsKeyboardBackend
        self._thread_factory = thread_factory or threading.Thread
        self._condition = threading.Condition(threading.RLock())
        self._state = HookLifecycleState.STOPPED
        self._generation = 0
        self._generation_results: dict[int, KeyboardHookError | None] = {}
        self._last_error: KeyboardHookError | None = None
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._backend: _KeyboardBackend | None = None
        self._callback: object | None = None
        self._hook_handle: object | None = None
        self._engine = KeyboardDecisionEngine()
        self._stop_requested = False
        self._control_error: KeyboardHookError | None = None

        self._digit_detected.connect(
            self._deliver_digit,
            Qt.ConnectionType.QueuedConnection,
        )
        self._digit_intent_detected.connect(
            self._deliver_digit_intent,
            Qt.ConnectionType.QueuedConnection,
        )
        self._failure_detected.connect(
            self._deliver_failure,
            Qt.ConnectionType.QueuedConnection,
        )

    @property
    def state(self) -> HookLifecycleState:
        with self._condition:
            return self._state

    @property
    def last_error(self) -> KeyboardHookError | None:
        with self._condition:
            return self._last_error

    @property
    def is_running(self) -> bool:
        with self._condition:
            thread = self._thread
            return self._state is HookLifecycleState.RUNNING and bool(
                thread is not None and thread.is_alive()
            )

    def set_enabled(self, enabled: bool) -> None:
        self._input_snapshot = replace(self._input_snapshot, enabled=bool(enabled))

    def set_hover_hit_test(self, hover_hit_test: Callable[[], bool]) -> None:
        if not callable(hover_hit_test):
            raise TypeError("hover_hit_test must be callable")
        self._input_snapshot = replace(self._input_snapshot, hover_hit_test=hover_hit_test)

    def set_input_snapshot(self, snapshot: InputSnapshot) -> None:
        """Publish an immutable GUI sample for subsequent physical presses."""
        self._input_snapshot = replace(self._input_snapshot, routed_input=snapshot)

    def start(self, timeout: float = 2.0) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if sys.platform != "win32" and self._backend_factory is _WindowsKeyboardBackend:
            raise OSError("low-level keyboard hooks are available only on Windows")

        deadline = time.monotonic() + timeout
        with self._condition:
            while self._state is HookLifecycleState.STOPPING:
                self._wait_locked(deadline, "keyboard hook stop did not finish")

            if self._state is HookLifecycleState.RUNNING:
                return
            if self._state is HookLifecycleState.FAILED:
                raise self._last_error or KeyboardHookError("keyboard hook failed")

            if self._state is HookLifecycleState.STOPPED:
                self._generation += 1
                installation_generation = self._generation
                self._engine = KeyboardDecisionEngine()
                self._stop_requested = False
                self._control_error = None
                self._last_error = None
                self._backend = None
                self._thread_id = None
                self._callback = None
                self._hook_handle = None
                self._state = HookLifecycleState.STARTING
                try:
                    thread = self._thread_factory(
                        target=lambda: self._run_hook_worker(
                            installation_generation
                        ),
                        name="ShiyiKeyboardHook",
                        daemon=False,
                    )
                except BaseException:
                    error = KeyboardHookError(
                        "keyboard hook thread construction failed"
                    )
                    self._thread = None
                    self._last_error = error
                    self._generation_results[installation_generation] = error
                    self._state = HookLifecycleState.FAILED
                    self._condition.notify_all()
                    self._publish_failure(str(error))
                    raise error

                self._thread = thread
                try:
                    thread.start()
                except BaseException:
                    error = KeyboardHookError("keyboard hook thread start failed")
                    self._thread = None
                    self._last_error = error
                    self._generation_results[installation_generation] = error
                    self._state = HookLifecycleState.FAILED
                    self._condition.notify_all()
                    self._publish_failure(str(error))
                    raise error
            else:
                installation_generation = self._generation

            installation_thread = self._thread
            try:
                while (
                    self._generation == installation_generation
                    and self._thread is installation_thread
                    and self._state
                    in (HookLifecycleState.STARTING, HookLifecycleState.STOPPING)
                ):
                    self._wait_locked(deadline, "keyboard hook start timed out")
            except TimeoutError:
                if (
                    self._generation == installation_generation
                    and self._thread is installation_thread
                    and self._state is HookLifecycleState.STARTING
                ):
                    self._stop_requested = True
                    self._state = HookLifecycleState.STOPPING
                    self._condition.notify_all()
                raise

            if (
                self._generation == installation_generation
                and self._thread is installation_thread
                and self._state is HookLifecycleState.RUNNING
            ):
                return
            generation_result = self._generation_results.get(
                installation_generation
            )
            if generation_result is not None:
                raise generation_result
            if (
                self._generation == installation_generation
                and self._state is HookLifecycleState.FAILED
            ):
                raise self._last_error or KeyboardHookError(
                    "keyboard hook start failed"
                )
            raise KeyboardHookError("keyboard hook start was cancelled")

    def stop(self, timeout: float = 2.0) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        deadline = time.monotonic() + timeout

        with self._condition:
            waited_for_existing_stop = False
            while self._state is HookLifecycleState.STOPPING:
                waited_for_existing_stop = True
                self._wait_locked(deadline, "keyboard hook shutdown timed out")

            if self._state is HookLifecycleState.STOPPED:
                return
            if self._state is HookLifecycleState.FAILED:
                if waited_for_existing_stop:
                    raise self._last_error or KeyboardHookError(
                        "keyboard hook shutdown failed"
                    )
                retry = self._take_failed_cleanup_locked()
                if retry is None:
                    self._reset_stopped_locked()
                    return
                self._state = HookLifecycleState.STOPPING
                self._condition.notify_all()
            else:
                retry = None

            if retry is None and self._state in (
                HookLifecycleState.STARTING,
                HookLifecycleState.RUNNING,
            ):
                self._stop_requested = True
                self._state = HookLifecycleState.STOPPING
                self._condition.notify_all()

            if retry is None:
                while (
                    self._state is HookLifecycleState.STOPPING
                    and self._backend is None
                    and self._thread is not None
                    and self._thread.is_alive()
                ):
                    self._wait_locked(deadline, "keyboard hook shutdown timed out")
                backend = self._backend
                thread_id = self._thread_id
                thread = self._thread
                stop_generation = self._generation
                # Serialize signaling with worker-side handle retirement.
                signal_stop = getattr(backend, "signal_stop", None)
                signaled = signal_stop is not None and signal_stop()

        if retry is not None:
            backend, handle = retry
            self._retry_failed_unhook(backend, handle)
            return

        if (
            not signaled
            and backend is not None
            and thread_id is not None
            and thread is not None
            and thread.is_alive()
        ):
            try:
                posted = bool(backend.post_quit(thread_id))
            except BaseException:
                posted = False
            if not posted:
                post_error = KeyboardHookError(
                    "keyboard hook shutdown request failed"
                )
                with self._condition:
                    if (
                        self._generation == stop_generation
                        and self._thread is thread
                        and thread.is_alive()
                        and self._state is HookLifecycleState.STOPPING
                    ):
                        self._stop_requested = False
                        self._control_error = None
                        self._last_error = post_error
                        self._state = HookLifecycleState.RUNNING
                        self._condition.notify_all()
                        self._publish_failure(str(post_error))
                        raise post_error

        if thread is not None:
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(remaining)
            if thread.is_alive():
                raise TimeoutError("keyboard hook shutdown timed out")

        with self._condition:
            result_known = stop_generation in self._generation_results
            generation_result = self._generation_results.get(stop_generation)
            if result_known:
                if generation_result is not None:
                    raise generation_result
                return
            if self._generation != stop_generation:
                raise KeyboardHookError(
                    "keyboard hook shutdown result unavailable"
                )
            if self._state is HookLifecycleState.FAILED:
                raise self._last_error or KeyboardHookError(
                    "keyboard hook shutdown failed"
                )
            if self._state is not HookLifecycleState.STOPPED:
                raise KeyboardHookError("keyboard hook shutdown did not complete")

    def _wait_locked(self, deadline: float, message: str) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(message)
        self._condition.wait(remaining)

    def _take_failed_cleanup_locked(
        self,
    ) -> tuple[_KeyboardBackend, object] | None:
        if self._backend is None or self._hook_handle is None:
            return None
        return self._backend, self._hook_handle

    def _retry_failed_unhook(
        self,
        backend: _KeyboardBackend,
        handle: object,
    ) -> None:
        try:
            removed = bool(backend.unhook(handle))
        except BaseException:
            removed = False
        if not removed:
            error = KeyboardHookError("keyboard hook unhook failed")
            with self._condition:
                self._last_error = error
                self._state = HookLifecycleState.FAILED
                self._condition.notify_all()
            self._publish_failure(str(error))
            raise error

        with self._condition:
            if self._hook_handle is handle:
                self._hook_handle = None
                self._callback = None
                self._backend = None
                self._thread_id = None
            self._generation_results[self._generation] = None
            self._reset_stopped_locked()

    def _reset_stopped_locked(self) -> None:
        self._engine = KeyboardDecisionEngine()
        self._stop_requested = False
        self._control_error = None
        self._state = HookLifecycleState.STOPPED
        self._condition.notify_all()

    def _run_hook_worker(self, generation: int) -> None:
        backend: _KeyboardBackend | None = None
        callback: object | None = None
        hook_handle: object | None = None
        public_error: KeyboardHookError | None = None
        phase = "start"
        unhook_confirmed = True

        try:
            backend = self._backend_factory()
            thread_id = backend.prepare()
            with self._condition:
                if generation != self._generation:
                    return
                self._backend = backend
                self._thread_id = thread_id
                self._condition.notify_all()
                if self._stop_requested:
                    return

            callback = backend.make_callback(self._native_callback_no_throw)
            with self._condition:
                if generation != self._generation:
                    return
                self._callback = callback

            hook_handle = backend.install(callback)
            if not hook_handle:
                raise _WorkerFailure(
                    "keyboard hook start failed",
                    backend.error("SetWindowsHookExW"),
                )

            # Seed keys already held when the hook was installed, before pumping messages.
            self._engine = KeyboardDecisionEngine(
                backend.held_modifiers(), held_digits=backend.held_digits(),
            )

            with self._condition:
                if generation != self._generation:
                    return
                self._hook_handle = hook_handle
                if self._stop_requested:
                    self._state = HookLifecycleState.STOPPING
                else:
                    self._state = HookLifecycleState.RUNNING
                self._condition.notify_all()
                should_stop = self._stop_requested

            if should_stop:
                return

            phase = "message loop"
            while True:
                result = backend.get_message()
                if result == 0:
                    with self._condition:
                        expected_stop = self._stop_requested
                    if expected_stop:
                        break
                    raise _WorkerFailure(
                        "keyboard hook message loop stopped unexpectedly"
                    )
                if result == -1:
                    raise _WorkerFailure(
                        "keyboard hook message loop failed",
                        backend.error("message wait"),
                    )
        except _WorkerFailure as error:
            public_error = KeyboardHookError(error.public_message)
        except BaseException:
            if phase == "start":
                public_error = KeyboardHookError("keyboard hook start failed")
            else:
                public_error = KeyboardHookError("keyboard hook message loop failed")
        finally:
            if hook_handle is not None and backend is not None:
                try:
                    unhook_confirmed = bool(backend.unhook(hook_handle))
                except BaseException:
                    unhook_confirmed = False
                if not unhook_confirmed:
                    public_error = KeyboardHookError("keyboard hook unhook failed")

            with self._condition:
                close_event = getattr(backend, "close_stop_event", None)
                if close_event is not None:
                    close_event()
                if (
                    generation == self._generation
                    and public_error is None
                    and self._control_error is not None
                ):
                    public_error = self._control_error

                self._generation_results[generation] = public_error
                if generation == self._generation:
                    self._engine = KeyboardDecisionEngine()
                    self._stop_requested = False
                    self._control_error = None
                    self._thread_id = None

                    if unhook_confirmed:
                        self._hook_handle = None
                        self._callback = None
                        self._backend = None
                    else:
                        self._hook_handle = hook_handle
                        self._callback = callback
                        self._backend = backend

                    if public_error is not None:
                        self._last_error = public_error
                        self._state = HookLifecycleState.FAILED
                    else:
                        self._state = HookLifecycleState.STOPPED
                self._condition.notify_all()

            if public_error is not None:
                self._publish_failure(str(public_error))

    def _native_callback_no_throw(
        self,
        n_code: int,
        w_param: int,
        l_param: int,
    ) -> int:
        try:
            return int(self._process_hook_event(n_code, w_param, l_param))
        except BaseException:
            self._record_callback_failure("keyboard hook callback failed")
            return self._call_next_no_throw(n_code, w_param, l_param)

    def _process_hook_event(self, n_code: int, w_param: int, l_param: int) -> int:
        if n_code < 0:
            return self._call_next_no_throw(n_code, w_param, l_param)

        message = int(w_param)
        if message not in _KEYDOWN_MESSAGES and message not in _KEYUP_MESSAGES:
            return self._call_next_no_throw(n_code, w_param, l_param)

        backend = self._backend
        if backend is None:
            raise RuntimeError("keyboard hook backend unavailable")
        key = backend.decode_key(l_param)
        vk_code = key.pairing_key
        is_down = message in _KEYDOWN_MESSAGES
        if vk_code in _MODIFIER_KEYS:
            self._engine.handle(vk_code, is_down, False, False)
            return self._call_next_no_throw(n_code, w_param, l_param)
        if _digit_for_virtual_key(vk_code) is None:
            return self._call_next_no_throw(n_code, w_param, l_param)

        digit = _digit_for_virtual_key(key.virtual_key)
        snapshot = self._input_snapshot
        enabled = snapshot.enabled and digit is not None
        hovered = False
        intent = None
        if (is_down and digit is not None and enabled and not self._engine.is_down(vk_code)
                and not self._engine.modifier_down and not key.alt_down):
            if snapshot.routed_input is not None:
                intent = snapshot.routed_input.digit_intent(digit)
                hovered = intent is not None
            else:
                try:
                    hovered = bool(snapshot.hover_hit_test())
                except BaseException:
                    self._engine.handle(vk_code, True, False, False)
                    self._record_callback_failure("keyboard hook hit test failed")
                    return self._call_next_no_throw(n_code, w_param, l_param)

        decision = self._engine.handle(
            vk_code,
            is_down=is_down,
            enabled=enabled,
            hovered=hovered,
            alt_down=key.alt_down,
        )
        if decision.digit is not None:
            try:
                if intent is None:
                    self._queue_digit(decision.digit)
                else:
                    self._digit_intent_detected.emit(intent)
            except BaseException:
                try:
                    self._engine.mark_press_passed_through(vk_code)
                except BaseException:
                    pass
                self._record_callback_failure("keyboard hook queued delivery failed")
                return self._call_next_no_throw(n_code, w_param, l_param)
        if decision.consume:
            return 1
        return self._call_next_no_throw(n_code, w_param, l_param)

    def _queue_digit(self, digit: int) -> None:
        self._digit_detected.emit(digit)

    def _call_next_no_throw(self, n_code: int, w_param: int, l_param: int) -> int:
        try:
            backend = self._backend
            if backend is None:
                return 0
            return int(
                backend.call_next(
                    self._hook_handle,
                    n_code,
                    w_param,
                    l_param,
                )
            )
        except BaseException:
            self._record_callback_failure("keyboard hook chaining failed")
            return 0

    def _record_callback_failure(self, message: str) -> None:
        try:
            error = KeyboardHookError(message)
            with self._condition:
                self._last_error = error
            self._publish_failure(message)
        except BaseException:
            pass

    def _publish_failure(self, message: str) -> None:
        try:
            self._failure_detected.emit(message)
        except BaseException:
            pass

    @Slot(int)
    def _deliver_digit(self, digit: int) -> None:
        self.digit_pressed.emit(digit)

    @Slot(object)
    def _deliver_digit_intent(self, intent: DigitIntent) -> None:
        self.digit_intent_pressed.emit(intent)

    @Slot(str)
    def _deliver_failure(self, message: str) -> None:
        self.hook_failed.emit(message)
