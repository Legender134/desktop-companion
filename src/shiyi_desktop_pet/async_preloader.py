"""Background worker that decodes giant HD WebP atlases off the Qt GUI thread."""

from __future__ import annotations

from collections.abc import Callable
import queue
import threading

from PySide6.QtCore import QObject, Signal


class AsyncAtlasPreloader(QObject):
    """Single-worker generation-tagged queue for non-blocking cold atlas decoding."""

    preloadFinished = Signal(int, object, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._lock = threading.Lock()
        self._generation = 0
        self._closed = False
        self._queue: queue.Queue[tuple[int, Callable[[], None], object] | None] = queue.Queue()
        self._thread: threading.Thread | None = None

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._worker_loop,
            name="DesktopCompanionAtlasPreloader",
            daemon=True,
        )
        self._thread.start()

    def request(self, work: Callable[[], None], payload: object) -> int:
        """Cancel any older queued request and schedule *work* on the worker thread."""
        with self._lock:
            if self._closed:
                return self._generation
            self._generation += 1
            gen = self._generation
            # Drain superseded items that haven't started decoding yet.
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
            self._ensure_thread()
            self._queue.put((gen, work, payload))
            return gen

    def cancel(self) -> int:
        """Invalidate any in-flight or queued preload so stale completions are ignored."""
        with self._lock:
            self._generation += 1
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
            return self._generation

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._generation += 1
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
            thread = self._thread
            if thread is not None and thread.is_alive():
                self._queue.put(None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.3)

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            gen, work, payload = item
            if gen != self.generation:
                continue
            error: BaseException | None = None
            try:
                work()
            except BaseException as exc:  # noqa: BLE001
                error = exc
            if gen != self.generation:
                continue
            with self._lock:
                if self._closed or gen != self._generation:
                    continue
            try:
                self.preloadFinished.emit(gen, payload, error)
            except RuntimeError:
                return
