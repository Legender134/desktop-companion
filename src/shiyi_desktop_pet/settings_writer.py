"""Serial, latest-wins persistence for debounced settings snapshots."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from threading import Condition, Thread
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, Signal, Slot

if TYPE_CHECKING:
    from .settings import AppSettings, SettingsStore


@dataclass(frozen=True, slots=True)
class _Write:
    generation: int
    store: SettingsStore
    settings: AppSettings


class SettingsWriter(QObject):
    """A single worker owns detached stores. Only the GUI retires commits."""

    completed = Signal(object)
    _ready = Signal()

    def __init__(self, store: SettingsStore, parent: QObject) -> None:
        super().__init__(parent)
        self._store = store
        self._condition = Condition()
        self._thread: Thread | None = None
        self._pending: _Write | None = None
        self._running = False
        self._closed = False
        self._generation = 0
        self._conflict: Exception | None = None
        self._results: list[tuple[_Write, Exception | None]] = []
        self._ready.connect(self._retire, Qt.ConnectionType.QueuedConnection)
        parent.destroyed.connect(self.close)
        store.writer = self

    def submit(self, settings: AppSettings) -> None:
        # AppSettings is frozen, but its per-pet, persona and binding maps are not.
        snapshot = deepcopy(settings)
        detached = self._store.detached()
        with self._condition:
            if self._closed:
                raise RuntimeError("Settings writer is closed")
            if self._conflict is not None:
                raise self._conflict
            self._generation += 1
            self._pending = _Write(self._generation, detached, snapshot)
            if self._thread is None:
                self._thread = Thread(target=self._run, name="DesktopCompanionSettings", daemon=True)
                try:
                    self._thread.start()
                except Exception:
                    self._thread = None
                    self._pending = None
                    self._condition.notify_all()
                    raise
            self._condition.notify()

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._pending is not None)
                work, self._pending = self._pending, None
                if work is None:
                    return
                self._running = True
            error = None
            try:
                work.store.save(work.settings)
            except Exception as exc:
                error = exc
            with self._condition:
                self._results.append((work, error))
                if error is not None and not work.store.save_generation:
                    from .settings import SettingsConflictError

                    if isinstance(error, SettingsConflictError):
                        # Drop queued stale-base writes so an external edit conflict
                        # is surfaced instead of silently overwritten.
                        self._conflict = error
                        self._pending = None
                self._running = False
                self._condition.notify_all()
            self._ready.emit()

    @Slot()
    def _retire(self) -> None:
        from .settings import SettingsConflictError

        with self._condition:
            results, self._results = self._results, []
        for work, error in results:
            if work.store.save_generation:
                self._store.accept_commit(work.store)
                if error is not None:
                    self._store.log_post_commit_error(error)
                    error = None
            if isinstance(error, SettingsConflictError) or work.generation == self._generation:
                self.completed.emit(error)

    def reconciled(self) -> None:
        """A synchronous commit after draining supersedes a failed snapshot."""
        with self._condition:
            self._conflict = None

    def drain(self) -> None:
        """Wait without processing unrelated GUI events during a transaction."""
        with self._condition:
            self._condition.wait_for(lambda: self._pending is None and not self._running)
        self._retire()

    @Slot()
    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        if self._thread is not None:
            self._thread.join()
        self._retire()
        if self._store.writer is self:
            self._store.writer = None
