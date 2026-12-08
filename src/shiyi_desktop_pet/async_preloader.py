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
        self._queue: queue.Queue[tuple[int, Callable[[], None], object, bool] | None] = queue.Queue()
        self._pending_lookahead_keys: set[object] = set()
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
            self._pending_lookahead_keys.clear()
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
            self._ensure_thread()
            self._queue.put((gen, work, payload, False))
            return gen

    def request_lookahead(self, dedupe_key: object, work: Callable[[], None]) -> None:
        """Quietly preload an upcoming row strip without bumping active generation."""
        with self._lock:
            if self._closed or dedupe_key in self._pending_lookahead_keys:
                return
            self._pending_lookahead_keys.add(dedupe_key)
            gen = self._generation
            self._ensure_thread()
            self._queue.put((gen, work, dedupe_key, True))

    def cancel(self) -> int:
        """Invalidate any in-flight or queued preload so stale completions are ignored."""
        with self._lock:
            self._generation += 1
            self._pending_lookahead_keys.clear()
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
            return self._generation

    def cancel_and_join(self) -> None:
        self.cancel()
        with self._lock:
            thread = self._thread
            if thread is not None and thread.is_alive():
                self._queue.put(None)
        if thread is not None:
            thread.join()

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._generation += 1
            self._pending_lookahead_keys.clear()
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
            gen, work, payload, is_lookahead = item
            if is_lookahead:
                try:
                    if gen == self.generation:
                        work()
                except BaseException:  # noqa: BLE001
                    pass
                finally:
                    with self._lock:
                        self._pending_lookahead_keys.discard(payload)
                continue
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
