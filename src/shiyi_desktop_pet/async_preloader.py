"""Decode and scale animation frames off the Qt GUI thread."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Collection
import ctypes
from dataclasses import dataclass, replace
import math
import os
import sys
import threading

from PySide6.QtCore import QObject, Signal, Qt
from PySide6.QtGui import QImage

from .models import RenderedFrame


def _system_memory_bytes() -> int | None:
    try:
        if sys.platform == "win32":
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MemoryStatusEx(dwLength=ctypes.sizeof(_MemoryStatusEx))
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullTotalPhys)
        elif hasattr(os, "sysconf"):
            return int(os.sysconf("SC_PAGE_SIZE")) * int(os.sysconf("SC_PHYS_PAGES"))
    except Exception:
        pass
    return None


def _default_surface_cache_bytes() -> int:
    total = _system_memory_bytes()
    if total is not None and total >= 15 * 1024**3:
        return 896 * 1024 * 1024
    return 448 * 1024 * 1024


def _default_decode_budget_bytes() -> int:
    total = _system_memory_bytes()
    if total is not None and total >= 15 * 1024**3:
        return 800 * 1024 * 1024
    if total is not None and total <= 8 * 1024**3:
        return 384 * 1024 * 1024
    return 544 * 1024 * 1024


_SURFACE_CACHE_BYTES = _default_surface_cache_bytes()
_RESIDENT_BUDGET_RATIO = 0.65
_DECODE_BUDGET_BYTES = _default_decode_budget_bytes()
_MAX_LOOKAHEAD = 32
_MAX_URGENT = 2
_MAX_STRIP_QUEUE = 16
_STRIP_WORKER_COUNT = min(3, max(2, (os.cpu_count() or 4) // 4))
_SurfaceKey = tuple[object, int, int, bool]
_ReadyFrame = tuple[RenderedFrame, QImage, QImage | None]
_FrameWork = Callable[[], RenderedFrame | tuple[RenderedFrame, QImage]]
_PrescaleRequest = tuple[object, _FrameWork, int, float]


def surface_sizes(
    frame: RenderedFrame,
    scale_percent: int,
    screen_dpr: float,
    *,
    cap_to_native: bool = False,
) -> tuple[int, int, int, int]:
    src_w, src_h = (
        frame.native_size
        if frame.native_size is not None
        else (frame.image.width(), frame.image.height())
    )
    logical_scale = (scale_percent / 100.0) / max(1.0, float(frame.pixel_ratio))
    width = max(1, round(src_w * logical_scale))
    height = max(1, round(src_h * logical_scale))
    phys_w = max(1, math.floor(width * screen_dpr + 0.5))
    phys_h = max(1, math.floor(height * screen_dpr + 0.5))
    if cap_to_native:
        phys_w = min(phys_w, max(1, src_w))
        phys_h = min(phys_h, max(1, src_h))
    return width, height, phys_w, phys_h


def scale_surface(
    frame: RenderedFrame,
    scale_percent: int,
    screen_dpr: float,
    *,
    cap_to_native: bool = False,
) -> QImage:
    """Prepare a physical-size image, falling back to its source for enormous windows."""
    image = frame.image
    if image.format() != QImage.Format.Format_ARGB32_Premultiplied:
        image = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    _, _, width, height = surface_sizes(
        frame, scale_percent, screen_dpr, cap_to_native=cap_to_native
    )
    if width * height * 4 > _SURFACE_CACHE_BYTES:
        return image
    if (image.width(), image.height()) != (width, height):
        image = image.scaled(
            width,
            height,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        if image.isNull():
            return frame.image
    elif image is frame.image and image.devicePixelRatio() != screen_dpr:
        image = QImage(image)
    if image.devicePixelRatio() != screen_dpr:
        image.setDevicePixelRatio(screen_dpr)
    return image


def compact_rendered_frame(
    frame: RenderedFrame,
    surface: QImage,
    scale_percent: int,
    screen_dpr: float,
    *,
    cap_to_native: bool = False,
) -> RenderedFrame:
    """Drop native UHD pixel buffers once a display-sized surface has been built."""
    native_size = (
        frame.native_size
        if frame.native_size is not None
        else (frame.image.width(), frame.image.height())
    )
    if frame.image is surface and frame.body_image is surface and frame.native_size == native_size:
        return frame
    if frame.body_image is frame.image:
        body_image = surface
    else:
        logical_scale = (scale_percent / 100.0) / max(1.0, float(frame.pixel_ratio))
        body_w = max(1, math.floor(max(1, round(frame.body_rect.width() * logical_scale)) * screen_dpr + 0.5))
        body_h = max(1, math.floor(max(1, round(frame.body_rect.height() * logical_scale)) * screen_dpr + 0.5))
        if cap_to_native:
            body_w = min(body_w, max(1, frame.body_rect.width()))
            body_h = min(body_h, max(1, frame.body_rect.height()))
        body_image = frame.body_image
        if (
            body_w * body_h < body_image.width() * body_image.height()
            and body_w * body_h * 4 <= _SURFACE_CACHE_BYTES
        ):
            scaled_body = body_image.scaled(
                body_w,
                body_h,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )
            if not scaled_body.isNull():
                body_image = scaled_body
    return replace(frame, image=surface, body_image=body_image, native_size=native_size)


def window_mask_image(
    frame: RenderedFrame, surface: QImage, scale_percent: int, screen_dpr: float
) -> QImage:
    """Build the one-bit mask at window coordinates, even on high-DPI screens."""
    width, height, _, _ = surface_sizes(frame, scale_percent, screen_dpr)
    if not surface.isNull() and (surface.width(), surface.height()) == (width, height):
        mask = surface.createAlphaMask()
    else:
        if width * height * 4 > _SURFACE_CACHE_BYTES:
            return QImage()
        source = surface if not surface.isNull() else frame.image
        if (source.width(), source.height()) != (width, height):
            source = source.scaled(
                width,
                height,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )
        mask = source.createAlphaMask()
    if getattr(frame, "mirrored", False) and not mask.isNull():
        mask = mask.flipped(Qt.Orientation.Horizontal)
    return mask


def _surface_key(
    identity: object, scale_percent: int, screen_dpr: float, cap_to_native: bool = False
) -> _SurfaceKey:
    return identity, scale_percent, round(screen_dpr * 1000), cap_to_native


@dataclass(frozen=True)
class _CacheEntry:
    surface: QImage
    frame: RenderedFrame | None
    mask: QImage | None
    size: int
    priority: int = 0
    tag: object = None


class SurfaceCache:
    """Share immutable render surfaces across the GUI and preloader, within a byte budget."""

    def __init__(self, max_bytes: int | None = None) -> None:
        self._max_bytes = _SURFACE_CACHE_BYTES if max_bytes is None else max_bytes
        self._lock = threading.Lock()
        self._resident: OrderedDict[_SurfaceKey, _CacheEntry] = OrderedDict()
        self._stream: OrderedDict[_SurfaceKey, _CacheEntry] = OrderedDict()
        self._resident_bytes = 0
        self._stream_bytes = 0
        self._bytes_used = 0
        self._epoch = 0

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def resident_budget_bytes(self) -> int:
        return int(self._max_bytes * _RESIDENT_BUDGET_RATIO)

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    @property
    def bytes_used(self) -> int:
        with self._lock:
            return self._bytes_used

    @property
    def resident_bytes(self) -> int:
        with self._lock:
            return self._resident_bytes

    @property
    def stream_bytes(self) -> int:
        with self._lock:
            return self._stream_bytes

    def available_stream_bytes(self) -> int:
        with self._lock:
            return max(0, self._max_bytes - self._resident_bytes)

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

    def get(
        self, identity: object, scale_percent: int, screen_dpr: float, *, cap_to_native: bool = False
    ) -> QImage | None:
        entry = self._get(_surface_key(identity, scale_percent, screen_dpr, cap_to_native))
        return entry.surface if entry is not None else None

    def get_ready(
        self, key: _SurfaceKey, *, resident: bool = False, priority: int = 0, tag: object = None
    ) -> _ReadyFrame | None:
        with self._lock:
            entry = self._resident.get(key)
            if entry is not None:
                if resident and entry.frame is not None and (
                    priority > entry.priority or (tag is not None and tag != entry.tag)
                ):
                    entry = replace(
                        entry, priority=max(priority, entry.priority), tag=tag if tag is not None else entry.tag
                    )
                    self._resident[key] = entry
                self._resident.move_to_end(key)
            else:
                entry = self._stream.get(key)
                if entry is not None:
                    if (resident and entry.frame is not None
                            and self._reserve_resident_room_locked(entry.size, priority)):
                        entry = replace(entry, priority=priority, tag=tag if tag is not None else entry.tag)
                        del self._stream[key]
                        self._stream_bytes -= entry.size
                        self._resident[key] = entry
                        self._resident_bytes += entry.size
                    else:
                        self._stream.move_to_end(key)
            if entry is not None and entry.frame is not None:
                return entry.frame, entry.surface, entry.mask
            return None

    def contains_ready_key(self, key: _SurfaceKey) -> bool:
        """Check whether *key* has a ready frame without mutating LRU ordering."""
        with self._lock:
            entry = self._resident.get(key)
            if entry is None:
                entry = self._stream.get(key)
            return entry is not None and entry.frame is not None

    def contains_ready(
        self, identity: object, scale_percent: int, screen_dpr: float, *, cap_to_native: bool = False
    ) -> bool:
        return self.contains_ready_key(_surface_key(identity, scale_percent, screen_dpr, cap_to_native))

    def _pop_lowest_priority_resident_locked(self) -> tuple[_SurfaceKey, _CacheEntry]:
        victim_key: _SurfaceKey | None = None
        victim_prio: int | None = None
        for k, entry in self._resident.items():
            if victim_prio is None or entry.priority < victim_prio:
                victim_key = k
                victim_prio = entry.priority
                if victim_prio <= 0:
                    break
        assert victim_key is not None
        victim = self._resident.pop(victim_key)
        self._resident_bytes -= victim.size
        self._bytes_used -= victim.size
        return victim_key, victim

    def _reserve_resident_room_locked(self, size: int, priority: int) -> bool:
        budget = self.resident_budget_bytes
        needed = self._resident_bytes + size - budget
        if needed <= 0:
            return True
        if needed > sum(item.size for item in self._resident.values() if item.priority <= priority):
            return False
        while self._resident_bytes + size > budget:
            key, victim = self._pop_lowest_priority_resident_locked()
            self._stream[key] = victim
            self._stream.move_to_end(key, last=False)
            self._stream_bytes += victim.size
            self._bytes_used += victim.size
        return True

    def demote_resident_except(
        self,
        *,
        scale_percent: int | None = None,
        screen_dpr: float | None = None,
        cap_to_native: bool | None = None,
        tag_predicate: Callable[[object], bool] | None = None,
    ) -> int:
        """Move stale resident entries to the eviction front of _stream."""
        dpr_key = round(screen_dpr * 1000) if screen_dpr is not None else None
        demoted = 0
        with self._lock:
            stale: list[_SurfaceKey] = []
            for key, entry in self._resident.items():
                if scale_percent is not None and key[1] != scale_percent:
                    stale.append(key)
                elif dpr_key is not None and key[2] != dpr_key:
                    stale.append(key)
                elif cap_to_native is not None and key[3] != cap_to_native:
                    stale.append(key)
                elif tag_predicate is not None and not tag_predicate(entry.tag):
                    stale.append(key)
            for key in stale:
                entry = self._resident.pop(key)
                self._resident_bytes -= entry.size
                self._stream[key] = entry
                self._stream.move_to_end(key, last=False)
                self._stream_bytes += entry.size
                demoted += 1
        return demoted

    def put(
        self,
        identity: object,
        scale_percent: int,
        screen_dpr: float,
        surface: QImage,
        *,
        frame: RenderedFrame | None = None,
        mask: QImage | None = None,
        resident: bool = False,
        priority: int = 0,
        tag: object = None,
        epoch: int | None = None,
        cap_to_native: bool = False,
    ) -> bool:
        key = _surface_key(identity, scale_percent, screen_dpr, cap_to_native)
        images = (surface,) if frame is None else (surface, frame.image, frame.body_image)
        if mask is not None:
            images = (*images, mask)
        size = sum({image.cacheKey(): image.sizeInBytes() for image in images}.values())
        if not 0 < size <= self._max_bytes:
            return False
        with self._lock:
            if epoch is not None and epoch != self._epoch:
                return False
            existing = self._resident.pop(key, None)
            if existing is not None:
                self._resident_bytes -= existing.size
                self._bytes_used -= existing.size
                resident = True
                priority = max(priority, existing.priority)
                if tag is None:
                    tag = existing.tag
            else:
                existing = self._stream.pop(key, None)
                if existing is not None:
                    self._stream_bytes -= existing.size
                    self._bytes_used -= existing.size
            if existing is not None and existing.frame is not None and frame is None:
                surface, frame, mask, size = existing.surface, existing.frame, existing.mask, existing.size
            resident = resident and self._reserve_resident_room_locked(size, priority)
            while self._bytes_used + size > self._max_bytes:
                if self._stream:
                    _, victim = self._stream.popitem(last=False)
                    self._stream_bytes -= victim.size
                    self._bytes_used -= victim.size
                else:
                    self._pop_lowest_priority_resident_locked()
            entry = _CacheEntry(surface, frame, mask, size, priority, tag)
            if resident:
                self._resident[key] = entry
                self._resident_bytes += size
            else:
                self._stream[key] = entry
                self._stream_bytes += size
            self._bytes_used += size
            return True

    def clear(self) -> None:
        with self._lock:
            self._resident.clear()
            self._stream.clear()
            self._resident_bytes = 0
            self._stream_bytes = 0
            self._bytes_used = 0
            self._epoch += 1


@dataclass(frozen=True)
class _FrameRequest:
    scale_percent: int
    screen_dpr: float
    epoch: int
    resident: bool
    target_version: int
    priority: int = 0
    tag: object = None
    cap_to_native: bool = False


@dataclass
class _Job:
    key: object
    work: Callable[[], object]
    frame: _FrameRequest | None = None
    publish: bool = False
    payload: object = None
    urgent: bool = False
    cancelled: bool = False


class PreloadCancelled(Exception):
    """The requested opening frame could not be published for the current target."""


@dataclass
class _StripOpening:
    payload: object
    identity: object | None


@dataclass
class _StripJob:
    key: object
    work: Callable[..., object]
    generation: int
    frame: _FrameRequest | None = None
    surface_bytes: int = 0
    decode_bytes: int = 0
    frame_identities: Collection[object] = ()
    stream_publish: bool = False
    stagger_decode: bool = False
    pinned: bool = False
    urgent: bool = False
    decoded: bool = False
    cancelled: bool = False
    opening: _StripOpening | None = None


@dataclass
class _DetachBarrier:
    remaining: int
    event: threading.Event

    def release(self) -> None:
        self.remaining -= 1
        if self.remaining <= 0:
            self.event.set()


class AsyncAtlasPreloader(QObject):
    """Prioritize current frames on the main worker and decode upcoming strips in parallel."""

    preloadFinished = Signal(int, object, object)
    frameFailed = Signal(int, object, object)
    frameReady = Signal(int, object)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        surface_cache: SurfaceCache | None = None,
        prepare_window_mask: bool = False,
        strip_workers: int = _STRIP_WORKER_COUNT,
        decode_budget_bytes: int | None = None,
    ) -> None:
        super().__init__(parent)
        self.surface_cache = surface_cache if surface_cache is not None else SurfaceCache()
        self._prepare_window_mask = prepare_window_mask
        self._max_strip_workers = max(1, int(strip_workers))
        self._decode_budget_bytes = (
            _DECODE_BUDGET_BYTES if decode_budget_bytes is None else max(1, int(decode_budget_bytes))
        )
        self._decode_bytes_used = 0
        self._condition = threading.Condition()
        self._generation = 0
        self._closed = False
        self._opening: _Job | None = None
        self._opening_strip: _StripJob | None = None
        self._stagger_next_strip = False
        self._decoding_successor: _StripJob | None = None
        self._urgent: OrderedDict[object, _Job] = OrderedDict()
        self._lookahead: OrderedDict[object, _Job] = OrderedDict()
        self._strip_queue: OrderedDict[object, _StripJob] = OrderedDict()
        self._thread: threading.Thread | None = None
        self._strip_threads: list[threading.Thread] = []
        self._active: tuple[int, _Job, list[_DetachBarrier]] | None = None
        self._active_strips: dict[int, tuple[_StripJob, list[_DetachBarrier]]] = {}
        self._target: tuple[int, int, bool] | None = None
        self._target_version = 0
        self._transient: tuple[_SurfaceKey, int, _ReadyFrame] | None = None
        self._watched_frame: tuple[_SurfaceKey, int] | None = None
        self._frame_errors: OrderedDict[object, Exception] = OrderedDict()
        self._unstoreable: set[_SurfaceKey] = set()
        self._valid_strip_keys: set[object] | None = None

    @property
    def generation(self) -> int:
        with self._condition:
            return self._generation

    @property
    def decode_budget_bytes(self) -> int:
        return self._decode_budget_bytes

    def _wake_worker(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._worker_loop,
                name="DesktopCompanionAtlasPreloader",
                daemon=True,
            )
            self._thread.start()
        self._condition.notify_all()

    def _wake_strip_workers(self) -> None:
        self._strip_threads = [t for t in self._strip_threads if t.is_alive()]
        needed = min(self._max_strip_workers, len(self._strip_queue) + len(self._active_strips))
        while len(self._strip_threads) < needed:
            idx = len(self._strip_threads)
            thread = threading.Thread(
                target=self._strip_worker_loop,
                name=f"DesktopCompanionStripDecoder-{idx}",
                daemon=True,
            )
            self._strip_threads.append(thread)
            thread.start()
        self._condition.notify_all()

    def _acquire_decode_budget(
        self, amount: int, is_current: Callable[[], bool], can_decode: Callable[[], bool]
    ) -> int:
        need = max(0, int(amount))
        with self._condition:
            while not can_decode() or (
                need > 0
                and self._decode_bytes_used > 0
                and self._decode_bytes_used + need > self._decode_budget_bytes
            ):
                if not is_current():
                    return -1
                self._condition.wait(timeout=0.05)
            if not is_current():
                return -1
            self._decode_bytes_used += need
            return need

    def _release_decode_budget(self, held: int) -> None:
        if held <= 0:
            return
        with self._condition:
            self._decode_bytes_used = max(0, self._decode_bytes_used - held)
            self._condition.notify_all()

    def request(
        self,
        work: Callable[[], None],
        payload: object,
        *,
        prescale: _PrescaleRequest | None = None,
        resident: bool = False,
        priority: int = 0,
        tag: object = None,
        cap_to_native: bool = False,
    ) -> int:
        """Invalidate older requests and schedule a clip-opening preload with completion."""
        with self._condition:
            if not self._closed:
                self._invalidate()
                if prescale is None:
                    self._opening = _Job(None, work, publish=True, payload=payload)
                else:
                    identity, render, scale, dpr = prescale
                    self._retarget(scale, dpr, cap_to_native=cap_to_native)
                    request = _FrameRequest(
                        scale,
                        dpr,
                        self.surface_cache.epoch,
                        resident,
                        self._target_version,
                        priority=priority,
                        tag=tag,
                        cap_to_native=cap_to_native,
                    )

                    def open_frame() -> RenderedFrame | tuple[RenderedFrame, QImage]:
                        work()
                        return render()

                    self._opening = _Job(
                        _surface_key(identity, scale, dpr, cap_to_native),
                        open_frame,
                        request,
                        publish=True,
                        payload=payload,
                    )
                self._wake_worker()
            return self._generation

    def request_lookahead(
        self, dedupe_key: object, work: Callable[[], None], *, pinned: bool = False
    ) -> None:
        """Quietly preload an upcoming strip in parallel under the current generation."""
        with self._condition:
            if self._closed or self._matching_strip_job(dedupe_key) is not None:
                return
            job = _StripJob(dedupe_key, work, self._generation, pinned=pinned)
            self._enqueue_strip_job(job)

    request_strip_prefetch = request_lookahead

    @staticmethod
    def _strip_error(exc: Exception) -> Exception:
        error = exc.with_traceback(None)
        error.__context__ = None
        error.__cause__ = None
        return error

    def _notify_preload(self, generation: int, payload: object, error: Exception | None) -> None:
        try:
            self.preloadFinished.emit(generation, payload, error)
        except RuntimeError:
            pass

    def _strip_is_current(self, job: _StripJob) -> bool:
        request = job.frame
        return (
            not self._closed
            and not job.cancelled
            and job.generation == self._generation
            and (
                request is None
                or (
                    request.target_version == self._target_version
                    and request.epoch == self.surface_cache.epoch
                )
            )
        )

    def _matching_strip_job(self, key: object, request: _FrameRequest | None = None) -> _StripJob | None:
        def matches(job: _StripJob) -> bool:
            return (
                job.key == key
                and self._strip_is_current(job)
                and (
                    request is None
                    or (
                        job.frame is not None
                        and job.frame.cap_to_native == request.cap_to_native
                    )
                )
            )

        queued = self._strip_queue.get(key)
        if queued is not None and matches(queued):
            return queued
        return next((job for job, _ in self._active_strips.values() if matches(job)), None)

    def _record_strip_error(self, job: _StripJob, error: Exception) -> None:
        request = job.frame
        assert request is not None
        with self._condition:
            if not self._strip_is_current(job):
                return
            keys = tuple(
                _surface_key(ident, request.scale_percent, request.screen_dpr, request.cap_to_native)
                for ident in job.frame_identities
            )
            for key in keys:
                self._frame_errors[key] = error
                if len(self._frame_errors) > _MAX_LOOKAHEAD * 2:
                    self._frame_errors.popitem(last=False)
        for key in keys or (job.key,):
            try:
                self.frameFailed.emit(job.generation, key, error)
            except RuntimeError:
                pass

    def _publish_strip_frame(
        self, job: _StripJob, identity: object, frame: RenderedFrame, surface: QImage
    ) -> bool:
        request = job.frame
        assert request is not None
        scale, dpr, cap = request.scale_percent, request.screen_dpr, request.cap_to_native
        if surface.isNull():
            return True
        mask = window_mask_image(frame, surface, scale, dpr) if self._prepare_window_mask else None
        compact = compact_rendered_frame(frame, surface, scale, dpr, cap_to_native=cap)
        with self._condition:
            if not self._strip_is_current(job):
                return False
            opening = job.opening
            if opening is not None and opening.identity is None:
                opening.identity = identity
            stored = self.surface_cache.put(
                identity, scale, dpr, surface, frame=compact, mask=mask,
                resident=request.resident, priority=request.priority, tag=request.tag,
                epoch=request.epoch, cap_to_native=cap,
            )
            key = _surface_key(identity, scale, dpr, cap)
            if not stored and request.epoch == self.surface_cache.epoch:
                if opening is not None and identity == opening.identity:
                    self._transient = key, request.epoch, (compact, surface, mask)
                else:
                    self._unstoreable.add(key)
            self._frame_errors.pop(key, None)
            self._notify_watched_frame(key, request.epoch)
            return True

    def _complete_opening_strip(self, job: _StripJob, error: Exception | None) -> None:
        opening = job.opening
        if opening is None:
            return
        request = job.frame
        assert request is not None
        job.opening = None
        self._opening_strip = None
        if not isinstance(error, PreloadCancelled) and not self._strip_is_current(job):
            error = PreloadCancelled("Opening strip target changed")
        elif error is None:
            key = _surface_key(
                opening.identity, request.scale_percent, request.screen_dpr, request.cap_to_native
            )
            if not self.surface_cache.contains_ready_key(key) and (
                self._transient is None or self._transient[:2] != (key, request.epoch)
            ):
                error = PreloadCancelled("Opening strip did not publish the requested frame")
        if error is not None:
            self._reset_strip_stagger()
        self._condition.notify_all()
        self._notify_preload(job.generation, opening.payload, error)

    def _reset_strip_stagger(self) -> None:
        self._stagger_next_strip = False
        self._decoding_successor = None

    def _run_strip_job(self, job: _StripJob) -> None:
        def is_current() -> bool:
            with self._condition:
                return self._strip_is_current(job)

        def can_start() -> bool:
            with self._condition:
                return self._strip_is_current(job) and (
                    job.frame is None or job.opening is not None or job.pinned or job.urgent
                    or self._valid_strip_keys is None or job.key in self._valid_strip_keys
                )

        def can_decode() -> bool:
            opening = self._opening_strip
            if opening is not None and opening is not job and not opening.decoded:
                return False
            successor = self._decoding_successor
            return successor is None or successor is job or job is opening or job.urgent

        def on_decoded() -> None:
            with self._condition:
                if job.decoded:
                    return
                job.decoded = True
                if self._decoding_successor is job:
                    self._decoding_successor = None
                    self._condition.notify_all()
                if job.opening is not None:
                    self._stagger_next_strip = job.stagger_decode
                    self._condition.notify_all()

        def on_frame(identity: object, frame: RenderedFrame, surface: QImage) -> bool:
            if not job.decoded:
                on_decoded()
            return self._publish_strip_frame(job, identity, frame, surface)

        error = None
        held = self._acquire_decode_budget(job.decode_bytes, can_start, can_decode)
        try:
            if held < 0 or not can_start():
                return
            if job.frame is None:
                job.work()
            elif job.stagger_decode:
                job.work(is_current, on_frame, on_decoded)
            elif job.stream_publish:
                job.work(is_current, on_frame)
            else:
                results = job.work(is_current)
                if isinstance(results, list):
                    for identity, frame, surface in results:
                        if not on_frame(identity, frame, surface):
                            break
        except Exception as exc:
            error = self._strip_error(exc)
            if job.frame is not None and job.opening is None:
                self._record_strip_error(job, error)
        finally:
            self._release_decode_budget(held)
            with self._condition:
                _, barriers = self._active_strips.pop(id(job))
                if self._decoding_successor is job:
                    self._decoding_successor = None
                    self._condition.notify_all()
                self._complete_opening_strip(job, error)
                for barrier in barriers:
                    barrier.release()

    def _new_strip_job(
        self,
        dedupe_key: object,
        batch_work: Callable[..., object],
        scale_percent: int,
        screen_dpr: float,
        *,
        resident: bool,
        priority: int,
        tag: object,
        decode_bytes: int,
        surface_bytes: int,
        frame_identities: Collection[object],
        stream_publish: bool,
        cap_to_native: bool,
        pinned: bool = False,
        urgent: bool = False,
        stagger_decode: bool = False,
    ) -> _StripJob:
        request = _FrameRequest(
            scale_percent, screen_dpr, self.surface_cache.epoch, resident, self._target_version,
            priority=priority, tag=tag, cap_to_native=cap_to_native,
        )
        return _StripJob(
            dedupe_key, batch_work, self._generation, request,
            surface_bytes=surface_bytes, decode_bytes=decode_bytes, frame_identities=frame_identities,
            stream_publish=stream_publish, stagger_decode=stagger_decode, pinned=pinned, urgent=urgent,
        )

    def request_opening_strip_batch(
        self,
        dedupe_key: object,
        batch_work: Callable[..., object],
        payload: object,
        scale_percent: int,
        screen_dpr: float,
        *,
        resident: bool = False,
        priority: int = 0,
        tag: object = None,
        decode_bytes: int = 0,
        surface_bytes: int = 0,
        frame_identities: Collection[object] = (),
        cap_to_native: bool = False,
        opening_identity: object = None,
        stagger_decode: bool = False,
    ) -> int:
        """Join a matching prefetch or decode the opening on the priority worker."""
        with self._condition:
            if self._closed:
                return self._generation
            self._retarget(scale_percent, screen_dpr, cap_to_native=cap_to_native)
            self._cancel_frame_opening()
            new_job = self._new_strip_job(
                dedupe_key, batch_work, scale_percent, screen_dpr,
                resident=resident, priority=priority, tag=tag, decode_bytes=decode_bytes,
                surface_bytes=surface_bytes, frame_identities=frame_identities,
                stream_publish=True, cap_to_native=cap_to_native, stagger_decode=stagger_decode,
            )
            existing = self._matching_strip_job(dedupe_key, new_job.frame)
            previous = self._opening_strip
            if previous is not None:
                if previous is not existing:
                    previous.cancelled = True
                self._complete_opening_strip(previous, PreloadCancelled("Opening strip superseded"))
            self._reset_strip_stagger()
            self._cancel_strip_jobs(keep=existing)

            key = _surface_key(opening_identity, scale_percent, screen_dpr, cap_to_native)
            if opening_identity is not None and self.surface_cache.contains_ready_key(key):
                self._condition.notify_all()
                self._notify_preload(self._generation, payload, None)
                return self._generation
            job = existing if existing is not None else new_job
            job.opening = _StripOpening(payload, opening_identity)
            self._opening_strip = job
            if existing is None:
                self._enqueue_strip_job(job)
            else:
                self._wake_worker()
            return self._generation

    def request_strip_batch(
        self,
        dedupe_key: object,
        batch_work: Callable[..., object],
        scale_percent: int,
        screen_dpr: float,
        *,
        resident: bool = False,
        priority: int = 0,
        tag: object = None,
        decode_bytes: int = 0,
        surface_bytes: int = 0,
        frame_identities: Collection[object] = (),
        stream_publish: bool = False,
        cap_to_native: bool = False,
        pinned: bool = False,
        urgent: bool = False,
        stagger_decode: bool = False,
    ) -> None:
        """Decode a row strip and stream-prescale its frames directly into SurfaceCache."""
        with self._condition:
            if self._closed:
                return
            self._retarget(scale_percent, screen_dpr, cap_to_native=cap_to_native)
            job = self._new_strip_job(
                dedupe_key, batch_work, scale_percent, screen_dpr,
                resident=resident, priority=priority, tag=tag, decode_bytes=decode_bytes,
                surface_bytes=surface_bytes, frame_identities=frame_identities,
                stream_publish=stream_publish, cap_to_native=cap_to_native, pinned=pinned,
                urgent=urgent, stagger_decode=stagger_decode,
            )
            existing = self._matching_strip_job(dedupe_key, job.frame)
            if existing is not None:
                existing.pinned |= pinned
                if urgent and not existing.urgent and existing.opening is None:
                    existing.urgent = True
                    self._wake_worker()
                return
            self._enqueue_strip_job(job)

    def _enqueue_strip_job(self, job: _StripJob) -> None:
        self._strip_queue[job.key] = job
        if len(self._strip_queue) > _MAX_STRIP_QUEUE:
            # Keep the opening, the urgent playhead, and the pinned next phase ahead of lookahead.
            for drop_key in reversed(self._strip_queue):
                candidate = self._strip_queue[drop_key]
                if candidate.opening is None and not candidate.urgent and not candidate.pinned:
                    del self._strip_queue[drop_key]
                    break
            else:
                for drop_key in reversed(self._strip_queue):
                    if self._strip_queue[drop_key].opening is None:
                        del self._strip_queue[drop_key]
                        break
        if job.opening is not None or job.urgent:
            self._wake_worker()
        else:
            self._wake_strip_workers()

    def prune_strip_batches(self, valid_keys: Collection[object]) -> None:
        """Drop queued/waiting strip batches that have fallen behind the playhead horizon."""
        valid = set(valid_keys)
        with self._condition:
            if self._closed:
                return
            self._valid_strip_keys = valid
            removed = False
            for key, job in tuple(self._strip_queue.items()):
                if job.frame is not None and job.opening is None and not job.pinned and key not in valid:
                    del self._strip_queue[key]
                    removed = True
            if removed:
                self._condition.notify_all()

    def inflight_strip_bytes(self) -> int:
        """Return total surface bytes of active and queued strips for the current target."""
        with self._condition:
            return sum(
                job.surface_bytes
                for job in (*self._strip_queue.values(), *(job for job, _ in self._active_strips.values()))
                if self._strip_is_current(job)
            )

    def retarget(
        self, scale_percent: int, screen_dpr: float, *, cap_to_native: bool = False
    ) -> None:
        """Drop work for obsolete display sizes and demote stale resident loops."""
        with self._condition:
            self._retarget(scale_percent, screen_dpr, cap_to_native=cap_to_native)

    def _retarget(self, scale_percent: int, screen_dpr: float, *, cap_to_native: bool) -> None:
        target = scale_percent, round(screen_dpr * 1000), cap_to_native
        if target == self._target:
            return
        self._target = target
        self._target_version += 1
        self._reset_strip_stagger()
        self._watched_frame = None
        for jobs in (self._urgent, self._lookahead):
            for key in tuple(jobs):
                if jobs[key].frame is not None:
                    del jobs[key]
        pending = self._opening
        if pending is not None and pending.frame is not None:
            self._opening = None
            self._notify_preload(self._generation, pending.payload, PreloadCancelled("Opening frame target changed"))
        for key, job in tuple(self._strip_queue.items()):
            if job.frame is not None:
                del self._strip_queue[key]
        if self._opening_strip is not None:
            self._complete_opening_strip(self._opening_strip, PreloadCancelled("Opening strip target changed"))
        self._transient = None
        self._frame_errors.clear()
        self._unstoreable.clear()
        self._valid_strip_keys = None
        self.surface_cache.demote_resident_except(
            scale_percent=scale_percent, screen_dpr=screen_dpr, cap_to_native=cap_to_native
        )
        self._condition.notify_all()

    def demote_resident_except(
        self,
        *,
        scale_percent: int | None = None,
        screen_dpr: float | None = None,
        tag_predicate: Callable[[object], bool] | None = None,
    ) -> int:
        return self.surface_cache.demote_resident_except(
            scale_percent=scale_percent, screen_dpr=screen_dpr, tag_predicate=tag_predicate
        )

    def _cancel_strip_jobs(self, *, keep: _StripJob | None = None) -> None:
        for key, job in tuple(self._strip_queue.items()):
            if job is not keep and job.opening is None and (job.cancelled or not job.pinned):
                del self._strip_queue[key]
        for job, _ in self._active_strips.values():
            if job is not keep and job.opening is None and not job.pinned:
                job.cancelled = True
        if self._opening_strip is None:
            self._stagger_next_strip = False
        if self._decoding_successor is not None and self._decoding_successor.cancelled:
            self._decoding_successor = None
        self._unstoreable.clear()
        self._valid_strip_keys = None

    def cancel_strip_work(self) -> None:
        """Discard stale lookahead while preserving opening and pinned next-phase work."""
        with self._condition:
            if self._closed:
                return
            self._cancel_strip_jobs()
            self._condition.notify_all()

    def prune_frames(
        self, valid_identities: Collection[object], scale_percent: int, screen_dpr: float,
        *, cap_to_native: bool = False,
    ) -> None:
        """Discard queued frame prescale jobs that have fallen behind the playhead."""
        valid = {
            _surface_key(identity, scale_percent, screen_dpr, cap_to_native) for identity in valid_identities
        }
        with self._condition:
            if self._closed:
                return
            for jobs in (self._urgent, self._lookahead):
                for key in tuple(jobs):
                    if jobs[key].frame is not None and key not in valid:
                        del jobs[key]

    def request_frame(
        self,
        identity: object,
        render: _FrameWork,
        scale_percent: int,
        screen_dpr: float,
        *,
        urgent: bool = False,
        resident: bool = False,
        priority: int = 0,
        tag: object = None,
        cap_to_native: bool = False,
    ) -> None:
        key = _surface_key(identity, scale_percent, screen_dpr, cap_to_native)
        with self._condition:
            if self._closed:
                return
            self._retarget(scale_percent, screen_dpr, cap_to_native=cap_to_native)
            if self.surface_cache.contains_ready_key(key):
                return
            epoch = self.surface_cache.epoch
            if self._transient is not None and self._transient[:2] == (key, epoch):
                return
            if key in self._frame_errors or key in self._unstoreable:
                return
            request = _FrameRequest(
                scale_percent,
                screen_dpr,
                epoch,
                resident,
                self._target_version,
                priority=priority,
                tag=tag,
                cap_to_native=cap_to_native,
            )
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

    def is_frame_cached(
        self, identity: object, scale_percent: int, screen_dpr: float, *, cap_to_native: bool = False
    ) -> bool:
        """Non-mutating cache/terminal-state probe for lookahead scheduling."""
        key = _surface_key(identity, scale_percent, screen_dpr, cap_to_native)
        if self.surface_cache.contains_ready_key(key):
            return True
        with self._condition:
            return key in self._frame_errors or key in self._unstoreable

    def ready_frame(
        self, identity: object, scale_percent: int, screen_dpr: float, *,
        cap_to_native: bool = False, resident: bool = False, priority: int = 0, tag: object = None,
    ) -> _ReadyFrame | None:
        key = _surface_key(identity, scale_percent, screen_dpr, cap_to_native)
        ready = self.surface_cache.get_ready(key, resident=resident, priority=priority, tag=tag)
        if ready is not None:
            return ready
        with self._condition:
            if self._transient is not None and self._transient[:2] == (key, self.surface_cache.epoch):
                return self._transient[2]
            error = self._frame_errors.pop(key, None)
        if error is not None:
            raise error
        return None

    def watch_frame(
        self, identity: object, scale_percent: int, screen_dpr: float, *, cap_to_native: bool = False
    ) -> None:
        """Notify once when the latest requested surface is ready for presentation."""
        key = _surface_key(identity, scale_percent, screen_dpr, cap_to_native)
        with self._condition:
            if self._closed:
                return
            epoch = self.surface_cache.epoch
            self._watched_frame = key, epoch
            self._notify_watched_frame(key, epoch)

    def _notify_watched_frame(self, key: _SurfaceKey, epoch: int) -> None:
        if self._watched_frame != (key, epoch) or self.surface_cache.epoch != epoch:
            return
        if not self.surface_cache.contains_ready_key(key) and (
            self._transient is None or self._transient[:2] != (key, epoch)
        ):
            return
        self._watched_frame = None
        try:
            self.frameReady.emit(self._generation, key)
        except RuntimeError:
            pass

    def _cancel_frame_opening(self) -> None:
        pending, self._opening = self._opening, None
        if pending is not None:
            self._notify_preload(self._generation, pending.payload, PreloadCancelled("Opening frame superseded"))
        active = self._active
        if active is not None:
            generation, job, _ = active
            if generation == self._generation and job.publish and not job.cancelled:
                job.cancelled = True
                self._notify_preload(generation, job.payload, PreloadCancelled("Opening frame superseded"))

    def cancel_opening(self) -> None:
        """Abandon the current opening without discarding unrelated lookahead or ready frames."""
        with self._condition:
            self._cancel_frame_opening()
            self._reset_strip_stagger()
            job = self._opening_strip
            if job is not None:
                if self._strip_queue.get(job.key) is job:
                    del self._strip_queue[job.key]
                job.cancelled = True
                self._complete_opening_strip(job, PreloadCancelled("Opening strip superseded"))
            else:
                self._condition.notify_all()

    def cancel(self) -> int:
        """Discard queued requests and invalidate delivery from the active job."""
        with self._condition:
            if not self._closed:
                self._invalidate()
            return self._generation

    def detach(self) -> threading.Event | None:
        """Invalidate work immediately and return a barrier covering all active workers."""
        with self._condition:
            if not self._closed:
                self._invalidate()
            active_lists: list[list[_DetachBarrier]] = []
            if self._active is not None:
                active_lists.append(self._active[2])
            for _, barriers in self._active_strips.values():
                active_lists.append(barriers)
            if not active_lists:
                return None
            barrier = _DetachBarrier(len(active_lists), threading.Event())
            for barriers in active_lists:
                barriers.append(barrier)
            return barrier.event

    def _invalidate(self) -> None:
        generation = self._generation
        self._generation += 1
        pending, self._opening = self._opening, None
        self._urgent.clear()
        self._lookahead.clear()
        self._strip_queue.clear()
        self._reset_strip_stagger()
        self._transient = None
        self._watched_frame = None
        self._frame_errors.clear()
        self._unstoreable.clear()
        self._valid_strip_keys = None
        if self._opening_strip is not None:
            self._complete_opening_strip(self._opening_strip, PreloadCancelled("Opening strip superseded"))
        if pending is not None:
            self._notify_preload(generation, pending.payload, PreloadCancelled("Opening frame superseded"))
        self._condition.notify_all()

    def shutdown(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._invalidate()
            self.surface_cache.clear()
            self._condition.notify_all()
            threads = [t for t in (self._thread, *self._strip_threads) if t is not None and t.is_alive()]
        for thread in threads:
            thread.join(timeout=0.3)

    def _next_job(self) -> _Job:
        if self._opening is not None:
            job, self._opening = self._opening, None
            return job
        if self._urgent:
            return self._urgent.popitem(last=False)[1]
        return self._lookahead.popitem(last=False)[1]

    def _worker_loop(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(
                    lambda: self._closed or self._next_priority_strip() is not None
                    or self._opening or self._urgent or self._lookahead
                )
                if self._closed:
                    return
                strip = self._next_priority_strip()
                if strip is not None:
                    self._claim_strip_job(strip)
                else:
                    job, generation = self._next_job(), self._generation
                    barriers: list[_DetachBarrier] = []
                    self._active = generation, job, barriers
            if strip is not None:
                self._run_strip_job(strip)
                del strip
            else:
                self._run_job(job, generation, barriers)
                del job

    def _next_priority_strip(self) -> _StripJob | None:
        opening = self._opening_strip
        if opening is not None and self._strip_queue.get(opening.key) is opening:
            return opening
        return next((job for job in self._strip_queue.values() if job.urgent), None)

    def _next_lookahead_strip(self) -> _StripJob | None:
        opening = self._opening_strip
        # Leave the second worker idle during the first successor's WebP read.
        if self._decoding_successor is not None or (opening is not None and not opening.decoded):
            return None
        return next((job for job in self._strip_queue.values() if not job.urgent), None)

    def _claim_strip_job(self, job: _StripJob) -> None:
        del self._strip_queue[job.key]
        self._active_strips[id(job)] = job, []
        if self._stagger_next_strip and job.stagger_decode and job.opening is None and not job.urgent:
            self._stagger_next_strip = False
            self._decoding_successor = job

    def _strip_worker_loop(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(self._lookahead_worker_ready)
                if self._closed:
                    return
                job = self._next_lookahead_strip()
                assert job is not None
                self._claim_strip_job(job)
            self._run_strip_job(job)
            del job

    def _lookahead_worker_ready(self) -> bool:
        return self._closed or self._next_lookahead_strip() is not None

    def _run_job(self, job: _Job, generation: int, barriers: list[_DetachBarrier]) -> None:
        ready = None
        error = None
        try:
            result = job.work()
            if not job.cancelled and job.frame is not None and result is not None:
                scale, dpr = job.frame.scale_percent, job.frame.screen_dpr
                cap = job.frame.cap_to_native
                if isinstance(result, tuple):
                    frame, surface = result
                else:
                    frame = result
                    surface = self.surface_cache.get(frame.identity, scale, dpr, cap_to_native=cap)
                    if surface is None:
                        surface = scale_surface(frame, scale, dpr, cap_to_native=cap)
                if not surface.isNull():
                    mask = window_mask_image(frame, surface, scale, dpr) if self._prepare_window_mask else None
                    compact = compact_rendered_frame(frame, surface, scale, dpr, cap_to_native=cap)
                    ready = compact, surface, mask
        except Exception as exc:
            error = self._strip_error(exc)
        finally:
            with self._condition:
                current = not self._closed and not job.cancelled and self._generation == generation
                frame_current = current and job.frame is not None and (
                    job.frame.target_version == self._target_version and job.frame.epoch == self.surface_cache.epoch
                )
                if frame_current:
                    self._store_ready(job, ready, error)
                self._active = None
                for barrier in barriers:
                    barrier.release()
        if job.publish and not job.cancelled:
            if not current or (job.frame is not None and not frame_current):
                error = PreloadCancelled("Opening preload target changed")
            elif job.frame is not None and ready is None and error is None:
                error = PreloadCancelled("Opening preload did not render a frame")
            self._notify_preload(generation, job.payload, error)
        elif frame_current and error is not None and job.urgent:
            try:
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
        cached = self.surface_cache.put(
            key[0],
            request.scale_percent,
            request.screen_dpr,
            surface,
            frame=frame,
            mask=mask,
            resident=request.resident,
            priority=request.priority,
            tag=request.tag,
            epoch=request.epoch,
            cap_to_native=request.cap_to_native,
        )
        if not cached and request.epoch == self.surface_cache.epoch:
            self.surface_cache.put(
                key[0],
                request.scale_percent,
                request.screen_dpr,
                surface,
                resident=request.resident,
                priority=request.priority,
                tag=request.tag,
                epoch=request.epoch,
                cap_to_native=request.cap_to_native,
            )
            if job.urgent or job.publish:
                self._transient = key, request.epoch, ready
            else:
                self._unstoreable.add(key)
        self._notify_watched_frame(key, request.epoch)
