"""Decode and scale animation frames off the Qt GUI thread."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
import math
import threading

from PySide6.QtCore import QObject, Signal, Qt
from PySide6.QtGui import QImage

from .models import RenderedFrame


_SURFACE_CACHE_BYTES = 384 * 1024 * 1024
_MAX_LOOKAHEAD = 24
_MAX_URGENT = 3
_SurfaceKey = tuple[object, int, int]
_ReadyFrame = tuple[RenderedFrame, QImage, QImage | None]
_PrescaleRequest = tuple[object, Callable[[], RenderedFrame], int, float]


def surface_sizes(
    frame: RenderedFrame, scale_percent: int, screen_dpr: float
) -> tuple[int, int, int, int]:
    logical_scale = (scale_percent / 100.0) / max(1.0, float(frame.pixel_ratio))
    width = max(1, round(frame.image.width() * logical_scale))
    height = max(1, round(frame.image.height() * logical_scale))
    return width, height, max(1, math.floor(width * screen_dpr + 0.5)), max(1, math.floor(height * screen_dpr + 0.5))


def scale_surface(frame: RenderedFrame, scale_percent: int, screen_dpr: float) -> QImage:
    """Prepare a physical-size image, falling back to its source for enormous windows."""
    image = frame.image
    if image.format() != QImage.Format.Format_ARGB32_Premultiplied:
        image = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    _, _, width, height = surface_sizes(frame, scale_percent, screen_dpr)
    if width * height * 4 > _SURFACE_CACHE_BYTES:
        return image
    if (image.width(), image.height()) != (width, height):
        image = image.scaled(width, height, Qt.AspectRatioMode.IgnoreAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
        if image.isNull():
            return frame.image
    elif image is frame.image and image.devicePixelRatio() != screen_dpr:
        image = QImage(image)
    if image.devicePixelRatio() != screen_dpr:
        image.setDevicePixelRatio(screen_dpr)
    return image


def window_mask_image(
    frame: RenderedFrame, surface: QImage, scale_percent: int, screen_dpr: float
) -> QImage:
    """Build the one-bit mask at window coordinates, even on high-DPI screens."""
    width, height, _, _ = surface_sizes(frame, scale_percent, screen_dpr)
    if (surface.width(), surface.height()) == (width, height):
        return surface.createAlphaMask()
    if width * height * 4 > _SURFACE_CACHE_BYTES:
        return QImage()
    source = frame.image
    if (source.width(), source.height()) != (width, height):
        source = source.scaled(width, height, Qt.AspectRatioMode.IgnoreAspectRatio,
                               Qt.TransformationMode.FastTransformation)
    return source.createAlphaMask()


def _surface_key(identity: object, scale_percent: int, screen_dpr: float) -> _SurfaceKey:
    return identity, scale_percent, round(screen_dpr * 1000)


@dataclass(frozen=True)
class _CacheEntry:
    surface: QImage
    frame: RenderedFrame | None
    mask: QImage | None
    size: int


class SurfaceCache:
    """Share immutable render surfaces across the GUI and preloader, within a byte budget."""

    def __init__(self, max_bytes: int = _SURFACE_CACHE_BYTES) -> None:
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._resident: OrderedDict[_SurfaceKey, _CacheEntry] = OrderedDict()
        self._stream: OrderedDict[_SurfaceKey, _CacheEntry] = OrderedDict()
        self._bytes_used = 0
        self._epoch = 0

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    @property
    def bytes_used(self) -> int:
        with self._lock:
            return self._bytes_used

    def __len__(self) -> int:
        with self._lock:
            return len(self._resident) + len(self._stream)

    def _get(self, key: _SurfaceKey) -> _CacheEntry | None:
        with self._lock:
            for items in (self._resident, self._stream):
                entry = items.get(key)
                if entry is not None:
                    items.move_to_end(key)
                    return entry
        return None

    def get(self, identity: object, scale_percent: int, screen_dpr: float) -> QImage | None:
        entry = self._get(_surface_key(identity, scale_percent, screen_dpr))
        return entry.surface if entry is not None else None

    def get_ready(self, key: _SurfaceKey) -> _ReadyFrame | None:
        entry = self._get(key)
        if entry is not None and entry.frame is not None:
            return entry.frame, entry.surface, entry.mask
        return None

    def put(
        self, identity: object, scale_percent: int, screen_dpr: float, surface: QImage,
        *, frame: RenderedFrame | None = None, mask: QImage | None = None,
        resident: bool = False, epoch: int | None = None,
    ) -> bool:
        key = _surface_key(identity, scale_percent, screen_dpr)
        images = (surface,) if frame is None else (surface, frame.image, frame.body_image)
        if mask is not None:
            images = (*images, mask)
        size = sum({image.cacheKey(): image.sizeInBytes() for image in images}.values())
        if not 0 < size <= self._max_bytes:
            return False
        with self._lock:
            if epoch is not None and epoch != self._epoch:
                return False
            # Streaming clips take any idle capacity and evict their own older
            # frames first. Small recurring idle/move cycles survive those scans.
            existing = self._resident.pop(key, None)
            if existing is not None:
                resident = True
            else:
                existing = self._stream.pop(key, None)
            if existing is not None:
                self._bytes_used -= existing.size
                if existing.frame is not None and frame is None:
                    surface, frame, mask, size = existing.surface, existing.frame, existing.mask, existing.size
            while self._bytes_used + size > self._max_bytes:
                _, victim = (self._stream if self._stream else self._resident).popitem(last=False)
                self._bytes_used -= victim.size
            (self._resident if resident else self._stream)[key] = _CacheEntry(surface, frame, mask, size)
            self._bytes_used += size
            return True

    def clear(self) -> None:
        with self._lock:
            self._resident.clear()
            self._stream.clear()
            self._bytes_used = 0
            self._epoch += 1


@dataclass(frozen=True)
class _FrameRequest:
    scale_percent: int
    screen_dpr: float
    epoch: int
    resident: bool
    target_version: int


@dataclass(frozen=True)
class _Job:
    key: object
    work: Callable[[], RenderedFrame | None]
    frame: _FrameRequest | None = None
    publish: bool = False
    payload: object = None
    urgent: bool = False


class AsyncAtlasPreloader(QObject):
    """Prioritize current frames over bounded lookahead on one generation-tagged worker."""

    preloadFinished = Signal(int, object, object)
    frameFailed = Signal(int, object, object)

    def __init__(
        self, parent: QObject | None = None, *, surface_cache: SurfaceCache | None = None,
        prepare_window_mask: bool = False,
    ) -> None:
        super().__init__(parent)
        self.surface_cache = surface_cache if surface_cache is not None else SurfaceCache()
        self._prepare_window_mask = prepare_window_mask
        self._condition = threading.Condition()
        self._generation = 0
        self._closed = False
        self._opening: _Job | None = None
        self._urgent: OrderedDict[object, _Job] = OrderedDict()
        self._lookahead: OrderedDict[object, _Job] = OrderedDict()
        self._thread: threading.Thread | None = None
        self._active: tuple[int, _Job, threading.Event] | None = None
        self._target: tuple[int, int] | None = None
        self._target_version = 0
        self._transient: tuple[_SurfaceKey, int, _ReadyFrame] | None = None
        self._frame_errors: OrderedDict[object, Exception] = OrderedDict()

    @property
    def generation(self) -> int:
        with self._condition:
            return self._generation

    def _wake_worker(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._worker_loop,
                                            name="DesktopCompanionAtlasPreloader", daemon=True)
            self._thread.start()
        self._condition.notify()

    def request(
        self, work: Callable[[], None], payload: object, *,
        prescale: _PrescaleRequest | None = None, resident: bool = False,
    ) -> int:
        """Invalidate older requests and schedule a clip-opening preload with completion."""
        with self._condition:
            if not self._closed:
                self._invalidate()
                if prescale is None:
                    self._opening = _Job(None, work, publish=True, payload=payload)
                else:
                    identity, render, scale, dpr = prescale
                    self._retarget(scale, dpr)
                    request = _FrameRequest(scale, dpr, self.surface_cache.epoch, resident, self._target_version)

                    def open_frame() -> RenderedFrame:
                        work()
                        return render()

                    self._opening = _Job(_surface_key(identity, scale, dpr), open_frame,
                                         request, publish=True, payload=payload)
                self._wake_worker()
            return self._generation

    def request_lookahead(self, dedupe_key: object, work: Callable[[], None]) -> None:
        """Quietly preload an upcoming strip under the current generation."""
        with self._condition:
            self._enqueue(_Job(dedupe_key, work), urgent=False)

    def retarget(self, scale_percent: int, screen_dpr: float) -> None:
        """Drop work for obsolete display sizes without discarding decoded or ready images."""
        with self._condition:
            self._retarget(scale_percent, screen_dpr)

    def _retarget(self, scale_percent: int, screen_dpr: float) -> None:
        target = scale_percent, round(screen_dpr * 1000)
        if target == self._target:
            return
        self._target = target
        self._target_version += 1
        for jobs in (self._urgent, self._lookahead):
            for key in tuple(jobs):
                if jobs[key].frame is not None:
                    del jobs[key]
        self._transient = None
        self._frame_errors.clear()

    def request_frame(
        self, identity: object, render: Callable[[], RenderedFrame], scale_percent: int, screen_dpr: float,
        *, urgent: bool = False, resident: bool = False,
    ) -> None:
        key = _surface_key(identity, scale_percent, screen_dpr)
        with self._condition:
            if self._closed:
                return
            self._retarget(scale_percent, screen_dpr)
            if self.surface_cache.get_ready(key) is not None:
                return
            epoch = self.surface_cache.epoch
            if self._transient is not None and self._transient[:2] == (key, epoch):
                return
            if key in self._frame_errors:
                return
            request = _FrameRequest(scale_percent, screen_dpr, epoch, resident, self._target_version)
            self._enqueue(_Job(key, render, request, urgent=urgent), urgent=urgent)

    def _enqueue(self, job: _Job, *, urgent: bool) -> None:
        if self._closed:
            return
        key = job.key
        if self._active is not None and self._active[0] == self._generation:
            active_job = self._active[1]
            if active_job.key == key and active_job.frame == job.frame:
                return
        if key in self._urgent:
            if urgent:
                self._urgent[key] = job
                self._urgent.move_to_end(key)
            return
        if urgent:
            self._lookahead.pop(key, None)
            self._urgent[key] = job
            if len(self._urgent) > _MAX_URGENT:
                self._urgent.popitem(last=False)
        else:
            if key in self._lookahead:
                return
            self._lookahead[key] = job
            if len(self._lookahead) > _MAX_LOOKAHEAD:
                self._lookahead.popitem(last=False)
        self._wake_worker()

    def ready_frame(
        self, identity: object, scale_percent: int, screen_dpr: float
    ) -> _ReadyFrame | None:
        key = _surface_key(identity, scale_percent, screen_dpr)
        ready = self.surface_cache.get_ready(key)
        if ready is not None:
            return ready
        with self._condition:
            if self._transient is not None and self._transient[:2] == (key, self.surface_cache.epoch):
                return self._transient[2]
            error = self._frame_errors.pop(key, None)
        if error is not None:
            raise error
        return None

    def cancel(self) -> int:
        """Discard queued requests and invalidate delivery from the active job."""
        with self._condition:
            if not self._closed:
                self._invalidate()
            return self._generation

    def detach(self) -> threading.Event | None:
        """Invalidate work immediately and let a file writer wait off the GUI thread."""
        with self._condition:
            if not self._closed:
                self._invalidate()
            return self._active[2] if self._active is not None else None

    def _invalidate(self) -> None:
        self._generation += 1
        self._opening = None
        self._urgent.clear()
        self._lookahead.clear()
        self._transient = None
        self._frame_errors.clear()

    def shutdown(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._invalidate()
            self.surface_cache.clear()
            self._condition.notify()
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.3)

    def _next_job(self) -> _Job:
        if self._opening is not None:
            job, self._opening = self._opening, None
            return job
        if self._urgent:
            return self._urgent.popitem()[1]
        return self._lookahead.popitem(last=False)[1]

    def _worker_loop(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._opening or self._urgent or self._lookahead)
                if self._closed:
                    return
                job, generation, done = self._next_job(), self._generation, threading.Event()
                self._active = generation, job, done
            self._run_job(job, generation, done)
            del job

    def _run_job(self, job: _Job, generation: int, done: threading.Event) -> None:
        ready = None
        error = None
        try:
            frame = job.work()
            if job.frame is not None and frame is not None:
                scale, dpr = job.frame.scale_percent, job.frame.screen_dpr
                surface = self.surface_cache.get(frame.identity, scale, dpr)
                if surface is None:
                    surface = scale_surface(frame, scale, dpr)
                mask = window_mask_image(frame, surface, scale, dpr) if self._prepare_window_mask else None
                ready = frame, surface, mask
        except Exception as exc:
            # Qt receives the error as data. Don't retain the worker stack and
            # any decoded atlas or frame buffers referenced by its locals.
            error = exc.with_traceback(None)
            error.__context__ = None
            error.__cause__ = None
        finally:
            with self._condition:
                current = not self._closed and self._generation == generation
                frame_current = current and job.frame is not None and (
                    job.frame.target_version == self._target_version and job.frame.epoch == self.surface_cache.epoch
                )
                if frame_current:
                    self._store_ready(job, ready, error)
                self._active = None
                done.set()
        try:
            if current and job.publish:
                self.preloadFinished.emit(generation, job.payload, error)
            elif frame_current and error is not None and job.urgent:
                self.frameFailed.emit(generation, job.key, error)
        except RuntimeError:
            pass

    def _store_ready(self, job: _Job, ready: _ReadyFrame | None, error: Exception | None) -> None:
        request, key = job.frame, job.key
        assert request is not None and isinstance(key, tuple)
        if error is not None:
            self._frame_errors[key] = error
            if len(self._frame_errors) > _MAX_LOOKAHEAD:
                self._frame_errors.popitem(last=False)
        if ready is None:
            return
        frame, surface, mask = ready
        cached = self.surface_cache.put(key[0], request.scale_percent, request.screen_dpr, surface,
                                        frame=frame, mask=mask, resident=request.resident, epoch=request.epoch)
        if not cached and request.epoch == self.surface_cache.epoch:
            # Even when retaining both the source and scaled buffers would
            # exceed the budget, reuse the scaled image when it fits on its own.
            self.surface_cache.put(key[0], request.scale_percent, request.screen_dpr, surface,
                                   resident=request.resident, epoch=request.epoch)
            if job.urgent or job.publish:
                self._transient = key, request.epoch, ready
