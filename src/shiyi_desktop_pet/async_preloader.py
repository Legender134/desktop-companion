"""Decode and scale animation frames off the Qt GUI thread."""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Callable, Collection
from contextlib import contextmanager, nullcontext
import ctypes
from dataclasses import dataclass, field, replace
import math
import os
import sys
import threading
from time import monotonic
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Signal, Qt
from PySide6.QtGui import QImage

from .models import RenderedFrame

if TYPE_CHECKING:
    from .render_resources import DecodeSession, ScopedSurfaceCache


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
    return _surface_budget_bytes(_system_memory_bytes())


def _surface_budget_bytes(total: int | None) -> int:
    if total is not None and total >= 24 * 1024**3:
        return 1280 * 1024 * 1024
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
# Briefly leave capacity for a click immediately after returning to idle.
# An older queued row may use all available workers on a slow machine.
_IDLE_PREFETCH_GRACE_SECONDS = 0.100


def _usable_logical_cpus() -> int:
    available = getattr(os, "process_cpu_count", None)
    if available is not None:
        return available() or 1
    if hasattr(os, "sched_getaffinity"):
        try:
            return len(os.sched_getaffinity(0)) or 1
        except OSError:
            pass
    if sys.platform == "win32":
        process_mask = ctypes.c_size_t()
        system_mask = ctypes.c_size_t()
        kernel = ctypes.windll.kernel32
        # GetCurrentProcess returns the pseudo-handle -1.
        if kernel.GetProcessAffinityMask(
            ctypes.c_void_p(-1), ctypes.byref(process_mask), ctypes.byref(system_mask)
        ):
            return process_mask.value.bit_count() or 1
    return os.cpu_count() or 1


def _strip_worker_count() -> int:
    default = min(5, max(1, 1 + _usable_logical_cpus() // 4))
    try:
        override = int(os.environ.get("DESKTOP_COMPANION_STRIP_WORKERS", ""))
    except ValueError:
        return default
    return override if 1 <= override <= 6 else default


_STRIP_WORKER_COUNT = _strip_worker_count()
_SurfaceKey = tuple[object, int, int, bool]
_ReadyFrame = tuple[RenderedFrame, QImage, QImage | None]
_FrameWork = Callable[[], RenderedFrame | tuple[RenderedFrame, QImage]]
_PrescaleRequest = tuple[object, _FrameWork, int, float]

_disposal = threading.local()


@contextmanager
def defer_image_disposal():
    """Keep evicted pixels alive until the outermost render lock exits."""
    queue = getattr(_disposal, "queue", None)
    if queue is not None:
        yield
        return
    queue = _disposal.queue = []
    try:
        yield
    finally:
        del _disposal.queue
        queue.clear()


def _discard_pixels(victim: object) -> None:
    _disposal.queue.append(victim)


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
    claims: dict[object, tuple[int, object, bool]] = field(default_factory=dict)


def collect_retired_images(clear: Callable[[], None]) -> list[QImage]:
    """Clear the closing owner's claims now and retain only its discarded image references."""
    images = []
    with defer_image_disposal():
        queue = _disposal.queue
        start = len(queue)
        clear()
        # Keep arbitrary tags and ownership records on the calling thread.
        for entry in queue[start:]:
            if isinstance(entry, _CacheEntry):
                images.append(entry.surface)
                if entry.frame is not None:
                    images.extend((entry.frame.image, entry.frame.body_image))
                if entry.mask is not None:
                    images.append(entry.mask)
    return images


def _surface_entry_bytes(surface: QImage, frame: RenderedFrame | None, mask: QImage | None) -> int:
    images = (surface,) if frame is None else (surface, frame.image, frame.body_image)
    if mask is not None:
        images = (*images, mask)
    return sum({
        image.cacheKey(): max(image.sizeInBytes(), len(getattr(image, "_strip_storage", ())))
        for image in images
    }.values())


class SurfaceCache:
    """Share immutable render surfaces across the GUI and preloader, within a byte budget."""

    def __init__(self, max_bytes: int | None = None) -> None:
        self._max_bytes = _SURFACE_CACHE_BYTES if max_bytes is None else max_bytes
        self._lock = threading.Lock()
        self._resident: OrderedDict[_SurfaceKey, _CacheEntry] = OrderedDict()
        self._stream: OrderedDict[_SurfaceKey, _CacheEntry] = OrderedDict()
        self._borrowed_raw: _SurfaceKey | None = None
        self._resident_bytes = 0
        self._stream_bytes = 0
        self._bytes_used = 0
        self._epoch = 0
        self._retired_owners: deque[object] = deque()
        self._owner_keys: dict[object, set[_SurfaceKey]] = {}
        self._owner_bytes: dict[object, int] = {}
        self._resident_usage: dict[object, int] = {}
        self._stream_usage: dict[object, int] = {}
        self._plans: dict[tuple[object, object], dict[_SurfaceKey, int]] = {}
        self._planned_keys: dict[_SurfaceKey, int] = {}
        self._planned_missing_bytes = 0
        self._planned_stream_bytes = 0
        self._orphaned_planned_keys: set[_SurfaceKey] = set()

    def retire_owner(self, owner: object) -> None:
        """Defer collection so a finalizer cannot mutate an in-progress cache operation."""
        self._retired_owners.append(owner)

    @contextmanager
    def _guard(self, *, reap: bool = True):
        with defer_image_disposal(), self._lock:
            while reap and self._retired_owners:
                self._release_owner_locked(self._retired_owners.popleft())
            yield

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def resident_budget_bytes(self) -> int:
        return int(self._max_bytes * _RESIDENT_BUDGET_RATIO)

    @property
    def epoch(self) -> int:
        with self._guard():
            return self._epoch

    @property
    def bytes_used(self) -> int:
        with self._guard():
            return self._bytes_used

    @property
    def resident_bytes(self) -> int:
        with self._guard():
            return self._resident_bytes

    @property
    def stream_bytes(self) -> int:
        with self._guard():
            return self._stream_bytes

    @property
    def planned_stream_bytes(self) -> int:
        with self._guard():
            return sum(self._planned_keys.values())

    def available_stream_bytes(self) -> int:
        with self._guard():
            return max(0, self._max_bytes - self._resident_bytes)

    def available_planning_bytes(self, reservation: object, *, owner: object = None) -> int:
        with self._guard():
            others = self._combined_plans_locked(exclude=(owner, reservation))
            return max(0, self._max_bytes - self._protected_bytes_locked(others))

    def reserve_stream_plan(
        self,
        reservation: object,
        frames: dict[object, int],
        scale_percent: int,
        screen_dpr: float,
        *,
        cap_to_native: bool = False,
        owner: object = None,
    ) -> bool:
        plan = {_surface_key(identity, scale_percent, screen_dpr, cap_to_native): max(0, size)
                for identity, size in frames.items()}
        with self._guard():
            slot = owner, reservation
            combined = self._combined_plans_locked(exclude=slot)
            for key, size in plan.items():
                combined[key] = max(size, combined.get(key, 0))
            usage = self._plan_usage_locked(combined)
            if self._resident_bytes + sum(usage) > self._max_bytes:
                return False
            self._plans[slot] = plan
            self._set_planned_keys_locked(combined, usage)
            # Keep eligible eviction victims until the publisher actually needs the
            # space. Planning can run on the GUI after a presentation commit.
            return True

    def release_stream_plan(self, reservation: object, *, owner: object = None) -> None:
        with self._guard():
            if self._plans.pop((owner, reservation), None) is not None:
                self._set_planned_keys_locked(self._combined_plans_locked())

    def lend_resident_tail(
        self, reservation: object, protected: Collection[_SurfaceKey], *, owner: object = None,
    ) -> dict[_SurfaceKey, tuple[int, object]]:
        """Pin ready return poses and lend only this owner's remaining resident claims."""
        with self._guard():
            requested = dict.fromkeys(protected)
            lent = {}
            for key, entry in tuple(self._resident.items()):
                if key in self._planned_keys or key in requested:
                    continue
                if owner is None:
                    lent[key] = entry.priority, entry.tag
                else:
                    claim = entry.claims.get(owner)
                    if not claim or not claim[2]:
                        continue
                    lent[key] = claim[:2]
                    self._set_claim_locked(key, entry, owner, (*claim[:2], False), resident=True)
                    retained = [priority for priority, _, pin in entry.claims.values() if pin]
                    if retained:
                        self._resident[key] = replace(entry, priority=max(retained))
                        continue
                self._demote_locked(key, clear_claims=False)
            # A sibling may have reserved bytes against now-evictable streams.
            # Retain the current pose first, then only as much of the cached
            # return prefix as fits without displacing any accepted reservation.
            slot = owner, reservation
            combined = self._combined_plans_locked(exclude=slot)
            remaining = self._max_bytes - self._protected_bytes_locked(combined)
            plan = {}
            for key in requested:
                entry = self._entry_locked(key)
                if entry is None or entry.frame is None:
                    continue
                cost = 0 if key in self._resident or key in combined else entry.size
                if cost <= remaining:
                    remaining -= cost
                    plan[key] = entry.size
                    combined[key] = max(combined.get(key, 0), entry.size)
            self._plans[slot] = plan
            self._set_planned_keys_locked(combined)
            return lent

    def restore_resident_tail(
        self, reservation: object, lent: dict[_SurfaceKey, tuple[int, object]], *,
        owner: object = None, owner_quota: int | None = None,
    ) -> None:
        """Reclaim surviving pixels with the usual shared-owner and quota checks."""
        for key, (priority, tag) in lent.items():
            self.get_ready(key, resident=True, priority=priority, tag=tag, owner=owner, owner_quota=owner_quota)
        self.release_stream_plan(reservation, owner=owner)

    def _combined_plans_locked(self, *, exclude=None) -> dict[_SurfaceKey, int]:
        combined = {}
        for slot, plan in self._plans.items():
            if slot != exclude:
                for key, size in plan.items():
                    combined[key] = max(size, combined.get(key, 0))
        return combined

    def _protected_bytes_locked(self, planned: dict[_SurfaceKey, int]) -> int:
        return self._resident_bytes + sum(self._plan_usage_locked(planned))

    def _plan_usage_locked(self, planned: dict[_SurfaceKey, int]) -> tuple[int, int]:
        stream = missing = 0
        for key, estimate in planned.items():
            entry = self._entry_locked(key)
            if entry is not None and key not in self._resident:
                stream += entry.size
            missing += self._missing_bytes(entry, estimate)
        return stream, missing

    @staticmethod
    def _missing_bytes(entry: _CacheEntry | None, estimate: int) -> int:
        # A scale-preview image is usable for painting but not a ready frame.
        # Its bytes can be reused when the complete replacement is published.
        if entry is None:
            return estimate
        return max(0, estimate - entry.size) if entry.frame is None else 0

    def _set_planned_keys_locked(
        self, planned: dict[_SurfaceKey, int], usage: tuple[int, int] | None = None,
    ) -> None:
        # Admission just computed both counts under this same cache lock.
        if usage is None:
            usage = self._plan_usage_locked(planned)
        self._planned_keys = planned
        self._planned_stream_bytes, self._planned_missing_bytes = usage
        for key in self._orphaned_planned_keys.difference(planned):
            _discard_pixels(self._remove_locked(key, resident=key in self._resident))

    def __len__(self) -> int:
        with self._guard():
            return len(self._resident) + len(self._stream)

    @staticmethod
    def _adjust(usage: dict, owner: object, delta: int) -> None:
        size = usage.get(owner, 0) + delta
        if size:
            usage[owner] = size
        else:
            usage.pop(owner, None)

    @classmethod
    def _account_shares(cls, usage: dict, entry: _CacheEntry, resident: bool, sign: int) -> None:
        owners = [owner for owner, claim in entry.claims.items() if not resident or claim[2]]
        if owners:
            share = sign * (entry.size // len(owners))
            for owner in owners:
                cls._adjust(usage, owner, share)

    def _set_claim_locked(self, key, entry, owner, claim, *, resident: bool) -> None:
        previous = entry.claims.get(owner)
        if claim == previous:
            return
        usage = self._resident_usage if resident else self._stream_usage
        self._account_shares(usage, entry, resident, -1)
        if claim is None:
            del entry.claims[owner]
            keys = self._owner_keys[owner]
            keys.remove(key)
            if not keys:
                del self._owner_keys[owner]
            self._adjust(self._owner_bytes, owner, -entry.size)
        else:
            entry.claims[owner] = claim
            if previous is None:
                self._owner_keys.setdefault(owner, set()).add(key)
                self._adjust(self._owner_bytes, owner, entry.size)
                self._orphaned_planned_keys.discard(key)
        self._account_shares(usage, entry, resident, 1)

    def _add_locked(self, key: _SurfaceKey, entry: _CacheEntry, *, resident: bool) -> None:
        if resident:
            self._resident[key] = entry
            self._resident_bytes += entry.size
            usage = self._resident_usage
        else:
            self._stream[key] = entry
            self._stream_bytes += entry.size
            usage = self._stream_usage
        if key in self._planned_keys:
            estimate = self._planned_keys[key]
            self._planned_missing_bytes -= estimate - self._missing_bytes(entry, estimate)
            if not resident:
                self._planned_stream_bytes += entry.size
        self._bytes_used += entry.size
        self._account_shares(usage, entry, resident, 1)
        for owner in entry.claims:
            self._owner_keys.setdefault(owner, set()).add(key)
            self._adjust(self._owner_bytes, owner, entry.size)

    def _remove_locked(self, key: _SurfaceKey, *, resident: bool) -> _CacheEntry:
        if key == self._borrowed_raw:
            self._borrowed_raw = None
        self._orphaned_planned_keys.discard(key)
        if resident:
            entry = self._resident.pop(key)
            self._resident_bytes -= entry.size
            usage = self._resident_usage
        else:
            entry = self._stream.pop(key)
            self._stream_bytes -= entry.size
            usage = self._stream_usage
        if key in self._planned_keys:
            estimate = self._planned_keys[key]
            self._planned_missing_bytes += estimate - self._missing_bytes(entry, estimate)
            if not resident:
                self._planned_stream_bytes -= entry.size
        self._bytes_used -= entry.size
        self._account_shares(usage, entry, resident, -1)
        for owner in entry.claims:
            keys = self._owner_keys[owner]
            keys.remove(key)
            if not keys:
                del self._owner_keys[owner]
            self._adjust(self._owner_bytes, owner, -entry.size)
        return entry

    def _get(self, key: _SurfaceKey, owner: object = None) -> _CacheEntry | None:
        with self._guard():
            for items in (self._resident, self._stream):
                entry = items.get(key)
                if entry is not None:
                    if owner is not None and owner not in entry.claims:
                        self._set_claim_locked(key, entry, owner, (0, None, False),
                                               resident=items is self._resident)
                    items.move_to_end(key)
                    return entry
        return None

    def get(
        self, identity: object, scale_percent: int, screen_dpr: float, *, cap_to_native: bool = False,
        owner: object = None,
    ) -> QImage | None:
        entry = self._get(_surface_key(identity, scale_percent, screen_dpr, cap_to_native), owner)
        return entry.surface if entry is not None else None

    def _entry_locked(self, key: _SurfaceKey) -> _CacheEntry | None:
        entry = self._resident.get(key)
        return entry if entry is not None else self._stream.get(key)

    def cached_frame(self, key: _SurfaceKey) -> _ReadyFrame | None:
        """Read immutable ready data without claiming or promoting it."""
        with self._guard(reap=False):
            entry = self._entry_locked(key)
            if entry is not None and entry.frame is not None:
                return entry.frame, entry.surface, entry.mask
            return None

    def get_ready(
        self, key: _SurfaceKey, *, resident: bool = False, priority: int = 0, tag: object = None,
        owner: object = None, owner_quota: int | None = None,
    ) -> _ReadyFrame | None:
        with self._guard(reap=resident):
            in_resident = key in self._resident
            entry = self._entry_locked(key)
            if entry is None:
                return None
            if (not in_resident and resident and entry.frame is not None
                    and self._reserve_resident_room_locked(key, entry.size, priority, owner, owner_quota)):
                self._remove_locked(key, resident=False)
                entry = replace(entry, priority=priority, tag=tag if tag is not None else entry.tag)
                self._add_locked(key, entry, resident=True)
                in_resident = True
            if owner is not None:
                previous = entry.claims.get(owner, (0, None, False))
                self._set_claim_locked(
                    key, entry, owner,
                    (max(priority, previous[0]), tag or previous[1], previous[2] or resident and in_resident),
                    resident=in_resident,
                )
            if in_resident:
                if resident and entry.frame is not None and (
                    priority > entry.priority or (tag is not None and tag != entry.tag)
                ):
                    self._resident[key] = entry = replace(
                        entry, priority=max(priority, entry.priority), tag=tag if tag is not None else entry.tag
                    )
                self._resident.move_to_end(key)
            else:
                self._stream.move_to_end(key)
            if entry.frame is not None:
                return entry.frame, entry.surface, entry.mask
            return None

    def contains_ready_key(self, key: _SurfaceKey) -> bool:
        with self._guard(reap=False):
            entry = self._entry_locked(key)
            return entry is not None and entry.frame is not None

    def are_frames_cached(self, keys: Collection[_SurfaceKey]) -> bool:
        with self._guard(reap=False):
            return all((entry := self._entry_locked(key)) is not None and entry.frame is not None for key in keys)

    def contains_ready(
        self, identity: object, scale_percent: int, screen_dpr: float, *, cap_to_native: bool = False
    ) -> bool:
        return self.contains_ready_key(_surface_key(identity, scale_percent, screen_dpr, cap_to_native))

    def _resident_demotions_locked(
        self, size: int, priority: int, owner: object = None, owner_quota: int | None = None,
        *, exclude: _SurfaceKey | None = None,
    ) -> list[_SurfaceKey] | None:
        replaced = self._resident.get(exclude)
        needed = self._resident_bytes + size - self.resident_budget_bytes
        if replaced is not None:
            needed -= replaced.size
        if needed <= 0:
            return []
        if owner_quota is None:
            owner_quota = self.resident_budget_bytes
        candidates = sorted((key for key in self._resident if key != exclude), key=lambda key: self._resident[key].priority)
        usage = self._resident_usage.copy()
        if replaced is not None:
            self._account_shares(usage, replaced, True, -1)
        demoted = []
        while needed > 0:
            borrowed = own = None
            for key in candidates:
                entry = self._resident[key]
                others = [who for who, claim in entry.claims.items() if claim[2] and who is not owner]
                if owner is not None and others:
                    if (usage.get(owner, 0) + size <= owner_quota
                            and all(usage.get(who, 0) > owner_quota for who in others)):
                        borrowed = key
                        break
                elif own is None and entry.priority <= priority:
                    own = key
            victim_key = borrowed if borrowed is not None else own
            if victim_key is None:
                return None
            candidates.remove(victim_key)
            victim = self._resident[victim_key]
            self._account_shares(usage, victim, True, -1)
            demoted.append(victim_key)
            needed -= victim.size
        return demoted

    def _demote_locked(self, key: _SurfaceKey, *, clear_claims: bool) -> None:
        entry = self._remove_locked(key, resident=True)
        if clear_claims:
            for owner, (priority, tag, _) in entry.claims.items():
                entry.claims[owner] = priority, tag, False
        self._add_locked(key, entry, resident=False)
        self._stream.move_to_end(key, last=False)

    def _reserve_resident_room_locked(
        self, key: _SurfaceKey, size: int, priority: int, owner: object = None, owner_quota: int | None = None,
    ) -> bool:
        demotions = self._resident_demotions_locked(size, priority, owner, owner_quota)
        if demotions is None:
            return False
        # A planned key is protected in either tier. Simulate the entire move
        # before changing claims, including victims that remain pinned as streams.
        protected = self._resident_bytes + self._planned_stream_bytes + self._planned_missing_bytes
        if key not in self._planned_keys:
            protected += size
        protected -= sum(self._resident[k].size for k in demotions if k not in self._planned_keys)
        if protected > self._max_bytes:
            return False
        for victim in demotions:
            self._demote_locked(victim, clear_claims=True)
        return True

    def demote_resident_except(
        self,
        *,
        scale_percent: int | None = None,
        screen_dpr: float | None = None,
        cap_to_native: bool | None = None,
        tag_predicate: Callable[[object], bool] | None = None,
        owner: object = None,
    ) -> int:
        """Move stale resident entries to the eviction front of _stream."""
        dpr_key = round(screen_dpr * 1000) if screen_dpr is not None else None
        with self._guard():
            stale: list[_SurfaceKey] = []
            for key, entry in self._resident.items():
                if owner is None:
                    tag = entry.tag
                else:
                    claim = entry.claims.get(owner)
                    if claim is None or not claim[2]:
                        continue
                    tag = claim[1]
                if not ((scale_percent is not None and key[1] != scale_percent)
                        or (dpr_key is not None and key[2] != dpr_key)
                        or (cap_to_native is not None and key[3] != cap_to_native)
                        or (tag_predicate is not None and not tag_predicate(tag))):
                    continue
                if owner is not None:
                    self._set_claim_locked(key, entry, owner, (claim[0], tag, False), resident=True)
                    priorities = [p for p, _, resident in entry.claims.values() if resident]
                    if priorities:
                        self._resident[key] = replace(entry, priority=max(priorities))
                        continue
                stale.append(key)
            for key in stale:
                self._demote_locked(key, clear_claims=False)
            return len(stale)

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
        owner: object = None,
        owner_quota: int | None = None,
        stream_quota: int | None = None,
        borrow_raw: bool = False,
    ) -> bool:
        key = _surface_key(identity, scale_percent, screen_dpr, cap_to_native)
        size = _surface_entry_bytes(surface, frame, mask)
        if not 0 < size <= self._max_bytes:
            return False
        with self._guard():
            if epoch is not None and epoch != self._epoch:
                return False
            old_resident = key in self._resident
            existing = self._entry_locked(key)
            claims = existing.claims.copy() if existing is not None else {}
            if existing is not None:
                if existing.frame is not None and frame is None:
                    surface, frame, mask, size = existing.surface, existing.frame, existing.mask, existing.size
                elif owner is not None and frame is not None and mask is None and existing.mask is not None:
                    mask = existing.mask
                    size = _surface_entry_bytes(surface, frame, mask)
                if old_resident:
                    priority = max(priority, existing.priority)
                    if owner is None and tag is None:
                        tag = existing.tag
            demotions = None
            if resident or old_resident:
                demotions = self._resident_demotions_locked(size, priority, owner, owner_quota, exclude=key)
                if demotions is None and old_resident and owner is not None:
                    if existing.frame is not None or frame is None or key not in self._planned_keys:
                        return False
                    # A larger planned frame can replace its preview in the stream tier.
                    claims = {who: (p, t, False) for who, (p, t, _) in claims.items()}
            keep_resident = demotions is not None
            old_size = existing.size if existing is not None else 0
            estimate = self._planned_keys.get(key, 0)
            missing = self._planned_missing_bytes - self._missing_bytes(existing, estimate)
            if frame is None:
                missing += max(0, estimate - size)
            needed = self._bytes_used - old_size + size + missing - self._max_bytes
            evictable = self._stream_bytes - self._planned_stream_bytes
            if existing is not None and not old_resident and key not in self._planned_keys:
                evictable -= old_size
            if demotions:
                evictable += sum(self._resident[victim].size for victim in demotions if victim not in self._planned_keys)
            extra_victims = []
            if needed > evictable:
                if owner is not None:
                    return False
                candidates = sorted(
                    (k for k in self._resident if k != key and k not in self._planned_keys and k not in (demotions or ())),
                    key=lambda k: self._resident[k].priority,
                )
                for victim in candidates:
                    extra_victims.append(victim)
                    evictable += self._resident[victim].size
                    if needed <= evictable:
                        break
                if needed > evictable:
                    return False

            if existing is not None:
                _discard_pixels(self._remove_locked(key, resident=old_resident))
            # Admission above accounts for both missing and already-published
            # reservations. Keep only one oversized source, never a second pool.
            if borrow_raw and self._borrowed_raw is not None:
                previous_raw = self._remove_locked(self._borrowed_raw, resident=False)
                needed -= previous_raw.size
                _discard_pixels(previous_raw)
            for victim in demotions or ():
                self._demote_locked(victim, clear_claims=True)
            while needed > 0 and self._stream_bytes > self._planned_stream_bytes:
                needed -= self._evict_stream_locked(stream_quota)
            for victim in extra_victims:
                if needed <= 0:
                    break
                removed = self._remove_locked(victim, resident=True)
                needed -= removed.size
                _discard_pixels(removed)
            if owner is not None:
                previous = claims.get(owner, (0, None, False))
                claims[owner] = (
                    max(priority, previous[0]), tag if tag is not None else previous[1],
                    keep_resident and (resident or previous[2]),
                )
            self._add_locked(key, _CacheEntry(surface, frame, mask, size, priority, tag, claims),
                             resident=keep_resident)
            if borrow_raw:
                self._borrowed_raw = key
            return True

    def _evict_stream_locked(self, stream_quota: int | None) -> int:
        victim_key = self._borrowed_raw
        if victim_key is None and stream_quota is not None:
            victim_key = next((key for key, entry in self._stream.items() if (
                key not in self._planned_keys and entry.claims
                and all(self._stream_usage.get(owner, 0) > stream_quota for owner in entry.claims)
            )), None)
        if victim_key is None:
            victim_key = next(key for key in self._stream if key not in self._planned_keys)
        victim = self._remove_locked(victim_key, resident=False)
        _discard_pixels(victim)
        return victim.size

    def discard_spent_cell(
        self, owner: object, actions: frozenset[object], *, before: int | None = None,
    ) -> bool:
        """Drop one private tail cell that a linear replay would evict before reaching it."""
        with self._guard():
            for key, entry in self._stream.items():
                if (key in self._planned_keys or entry.frame is None
                        or len(entry.claims) != 1 or owner not in entry.claims):
                    continue
                identity = entry.frame.identity
                if len(identity) != 5 or identity[1] not in actions:
                    continue
                # Only the displayed surface is counted. A full cache of earlier
                # distinct cells must precede this pose, even with no other pets.
                index = identity[3]
                if not isinstance(index, int) or (before is not None and index >= before):
                    continue
                if index * entry.surface.sizeInBytes() >= self._max_bytes:
                    _discard_pixels(self._remove_locked(key, resident=False))
                    return True
                if before is not None:
                    # Keep normal LRU ordering during playback. Reclaiming a later
                    # tail first would strand this prefix long after returning idle.
                    return False
        return False

    def release_owner(self, owner: object) -> None:
        with self._guard():
            self._release_owner_locked(owner)

    def _release_owner_locked(self, owner: object) -> None:
        removed = False
        for slot in tuple(self._plans):
            if slot[0] is owner:
                del self._plans[slot]
                removed = True
        if removed:
            self._set_planned_keys_locked(self._combined_plans_locked())
        for key in tuple(self._owner_keys.get(owner, ())):
            resident = key in self._resident
            entry = self._resident[key] if resident else self._stream[key]
            self._set_claim_locked(key, entry, owner, None, resident=resident)
            if not entry.claims and key not in self._planned_keys:
                _discard_pixels(self._remove_locked(key, resident=resident))
            elif resident:
                priorities = [p for p, _, claim_resident in entry.claims.values() if claim_resident]
                if priorities:
                    self._resident[key] = replace(entry, priority=max(priorities))
                else:
                    self._demote_locked(key, clear_claims=False)
            if not entry.claims and key in self._planned_keys:
                self._orphaned_planned_keys.add(key)

    def owner_stats(self, owner: object) -> tuple[int, int]:
        with self._guard():
            return len(self._owner_keys.get(owner, ())), self._owner_bytes.get(owner, 0)

    def clear(self) -> None:
        with defer_image_disposal(), self._lock:
            self._retired_owners.clear()
            _discard_pixels(self._resident)
            _discard_pixels(self._stream)
            self._resident = OrderedDict()
            self._stream = OrderedDict()
            self._borrowed_raw = None
            self._resident_bytes = 0
            self._stream_bytes = 0
            self._bytes_used = 0
            self._owner_keys.clear()
            self._owner_bytes.clear()
            self._resident_usage.clear()
            self._stream_usage.clear()
            self._plans.clear()
            self._orphaned_planned_keys.clear()
            self._set_planned_keys_locked({})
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


class OpeningBudgetExceeded(PreloadCancelled):
    """The complete opening cannot fit. Unlike a retarget, this is diagnostic."""


class DecodeBudgetBusy(PreloadCancelled):
    """Another composition holds bytes needed to complete this request."""


@dataclass
class _StripOpening:
    payload: object
    identity: object | None


@dataclass
class _StripOpeningGroup:
    payload: object
    generation: int
    cache: SurfaceCache | ScopedSurfaceCache
    keys: tuple[_SurfaceKey, ...]
    reservation: object = field(default_factory=object)
    remaining: set[int] = field(default_factory=set)
    promotions: dict[_SurfaceKey, tuple[int, object]] = field(default_factory=dict)
    completed: bool = False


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
    decoded_callback: bool = False
    stagger_decode: bool = False
    idle_prefetch: bool = False
    pinned: bool = False
    speculative: object | None = None
    latency_class: object | None = None
    urgent: bool = False
    decoded: bool = False
    cancelled: bool = False
    opening: _StripOpening | None = None
    opening_group: _StripOpeningGroup | None = None
    queued_at: float = field(default_factory=monotonic)
    admitted_bytes: int = 0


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
    _stripStartFailed = Signal(object, object, object)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        surface_cache: SurfaceCache | ScopedSurfaceCache | None = None,
        prepare_window_mask: bool = False,
        strip_workers: int = _STRIP_WORKER_COUNT,
        decode_budget_bytes: int | None = None,
        decode_session: DecodeSession | None = None,
    ) -> None:
        super().__init__(parent)
        self._decode_session = decode_session
        if decode_session is not None and surface_cache is None:
            surface_cache = decode_session.surface_cache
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
        self._opening_group: _StripOpeningGroup | None = None
        self._stagger_next_strip = False
        self._decoding_successor: _StripJob | None = None
        self._urgent: OrderedDict[object, _Job] = OrderedDict()
        self._lookahead: OrderedDict[object, _Job] = OrderedDict()
        self._strip_queue: OrderedDict[object, _StripJob] = OrderedDict()
        self._thread: threading.Thread | None = None
        self._strip_threads: list[threading.Thread] = []
        self._active: tuple[int, _Job, list[_DetachBarrier]] | None = None
        self._active_strips: dict[int, tuple[_StripJob, list[_DetachBarrier]]] = {}
        self._shared_strip_submission: tuple[_StripJob, int] | None = None
        self._strip_latencies: deque[float] = deque(maxlen=24)
        self._latency_classes: OrderedDict[object, deque[float]] = OrderedDict()
        self._target: tuple[int, int, bool] | None = None
        self._target_version = 0
        self._transient: tuple[_SurfaceKey, int, _ReadyFrame] | None = None
        self._watched_frame: tuple[_SurfaceKey, int] | None = None
        self._watch_owner: object | None = None
        self._watch_delivery: tuple[int, _SurfaceKey, int, _ReadyFrame] | None = None
        self._frame_errors: OrderedDict[object, Exception] = OrderedDict()
        self._unstoreable: set[_SurfaceKey] = set()
        self._valid_strip_keys: set[object] | None = None
        self._stripStartFailed.connect(self._on_strip_start_failed, Qt.ConnectionType.QueuedConnection)

    @property
    def generation(self) -> int:
        with defer_image_disposal(), self._condition:
            return self._generation

    @property
    def decode_budget_bytes(self) -> int:
        if self._decode_session is not None:
            return self._decode_session.resources.decode_budget_bytes
        return self._decode_budget_bytes

    def set_render_session(self, session: DecodeSession) -> None:
        with defer_image_disposal(), self._condition:
            if self._decode_session is session:
                return
            self._invalidate()
            self._decode_session = session
            self.surface_cache = session.surface_cache

    def _replace_transient(self, ready: tuple[_SurfaceKey, int, _ReadyFrame] | None) -> None:
        if self._transient is not None:
            _discard_pixels(self._transient)
        self._transient = ready

    def strip_horizon_rows(self, row_duration_ms: float, *, latency_class: object | None = None) -> int:
        """Keep current coverage plus time for recently observed queue-to-ready work."""
        if row_duration_ms <= 0:
            return 6
        with defer_image_disposal(), self._condition:
            latencies = sorted(self._strip_latencies if latency_class is None
                               else self._latency_classes.get(latency_class, ()))
        if not latencies:
            return 6
        recent_p90_ms = latencies[math.ceil(0.9 * len(latencies)) - 1]
        return min(8, max(6, 2 + math.ceil(recent_p90_ms / row_duration_ms)))

    def strip_recovery_ms(self, latency_class: object) -> float:
        """Use recent faster jobs to estimate when a newly queued row can first help."""
        with self._condition:
            samples = self._latency_classes.get(latency_class, ())
            if len(samples) < 4:
                return 0.0
            return sorted(samples)[len(samples) // 4]

    def _wake_worker(self) -> None:
        session = self._decode_session
        try:
            if session is not None:
                if self._opening or self._urgent or self._lookahead:
                    priority = 0 if self._opening is not None else (1 if self._urgent else 2)
                    session.resources.schedule(self, self._run_shared_ordinary, strip=False, priority=priority)
            elif self._thread is None or not self._thread.is_alive():
                thread = threading.Thread(
                    target=self._worker_loop, name="DesktopCompanionAtlasPreloader", daemon=True,
                )
                thread.start()
                self._thread = thread
        except Exception as exc:
            self._fail_unscheduled_frames(self._strip_error(exc))
            if session is None:
                # The local ordinary worker also owns urgent and opening strips.
                for job in tuple(self._strip_queue.values()):
                    if job.opening is not None or job.urgent:
                        self._fail_unscheduled_strip(job, exc)
        if session is not None:
            self._wake_strip_workers()
        self._condition.notify_all()

    def _fail_unscheduled_frames(self, error: Exception) -> None:
        generation = self._generation
        opening, self._opening = self._opening, None
        urgent = tuple(self._urgent)
        self._urgent.clear()
        self._lookahead.clear()
        if opening is not None:
            self._notify_preload(generation, opening.payload, error)
        for key in urgent:
            try:
                self.frameFailed.emit(generation, key, error)
            except RuntimeError:
                break

    def _wake_strip_workers(self) -> None:
        if self._decode_session is not None:
            session = self._decode_session
            while True:
                job = None if self._closed else self._next_priority_strip() or self._next_lookahead_strip()
                previous = self._shared_strip_submission
                if job is None:
                    if previous is not None:
                        self._shared_strip_submission = None
                        session.resources.cancel_scheduled_strip(self)
                    break
                priority = 0 if job.opening is not None or job.opening_group is not None else (1 if job.urgent else 2)
                if previous is not None and previous[0] is job and previous[1] == priority:
                    break
                submission = self._shared_strip_submission = (job, priority)
                try:
                    session.resources.schedule_strip(
                        self, lambda submitted=submission: self._run_shared_strip(submitted, session),
                        priority=priority, amount=job.decode_bytes,
                        queue_failure=lambda error, submitted=submission: self._queue_strip_start_failure(
                            session, submitted, error,
                        ),
                    )
                except Exception as exc:
                    self._shared_strip_submission = previous
                    if previous is None or previous[0] is not job:
                        self._fail_unscheduled_strip(job, self._strip_error(exc))
                    if previous is not None and self._strip_queue.get(previous[0].key) is previous[0]:
                        break
                else:
                    break
            self._condition.notify_all()
            return
        self._strip_threads = [t for t in self._strip_threads if t.is_alive()]
        needed = min(self._max_strip_workers, len(self._strip_queue) + len(self._active_strips))
        while len(self._strip_threads) < needed:
            idx = len(self._strip_threads)
            thread = threading.Thread(
                target=self._strip_worker_loop,
                name=f"DesktopCompanionStripDecoder-{idx}",
                daemon=True,
            )
            try:
                thread.start()
            except Exception as exc:
                # A successfully started sibling can consume remaining lookahead.
                if not self._strip_threads:
                    error = self._strip_error(exc)
                    for job in tuple(self._strip_queue.values()):
                        if job.opening is None and not job.urgent:
                            self._fail_unscheduled_strip(job, error)
                break
            self._strip_threads.append(thread)
        self._condition.notify_all()

    def _queue_strip_start_failure(
        self, session: DecodeSession, submission: tuple[_StripJob, int], error: Exception,
    ) -> None:
        # The resource condition is held. Take the preloader condition only
        # from the queued receiver to preserve the normal lock ordering.
        try:
            self._stripStartFailed.emit(session, submission, self._strip_error(error))
        except RuntimeError:
            pass

    def _on_strip_start_failed(
        self, session: DecodeSession, submission: tuple[_StripJob, int], error: Exception,
    ) -> None:
        with defer_image_disposal(), self._condition:
            if self._decode_session is session and self._shared_strip_submission is submission:
                self._shared_strip_submission = None
                self._fail_unscheduled_strip(submission[0], error)
                self._wake_strip_workers()

    def _fail_unscheduled_strip(self, job: _StripJob, error: Exception) -> None:
        if self._strip_queue.get(job.key) is not job:
            return
        del self._strip_queue[job.key]
        if job.opening is not None:
            self._complete_opening_strip(job, error)
        elif job.opening_group is self._opening_group and self._opening_group is not None:
            self._cancel_opening_group(error)
        elif job.frame is not None:
            self._record_strip_error(job, error, retryable=True)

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
        with defer_image_disposal(), self._condition:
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
        self, dedupe_key: object, work: Callable[[], None], *, pinned: bool = False, decode_bytes: int = 0
    ) -> None:
        """Quietly preload an upcoming strip in parallel under the current generation."""
        with defer_image_disposal(), self._condition:
            if self._closed or self._matching_strip_job(dedupe_key) is not None:
                return
            job = _StripJob(dedupe_key, work, self._generation, pinned=pinned, decode_bytes=decode_bytes)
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

    def _record_strip_error(self, job: _StripJob, error: Exception, *, retryable: bool = False) -> None:
        request = job.frame
        assert request is not None
        with defer_image_disposal(), self._condition:
            if not self._strip_is_current(job):
                return
            keys = tuple(
                _surface_key(ident, request.scale_percent, request.screen_dpr, request.cap_to_native)
                for ident in job.frame_identities
            )
            if not retryable and not isinstance(error, DecodeBudgetBusy):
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
        with defer_image_disposal(), self._condition:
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
            if request.epoch == self.surface_cache.epoch:
                exact_opening = opening is not None and identity == opening.identity
                watched = self._decode_session is not None and self._watched_frame == (key, request.epoch)
                if ((exact_opening and (self._decode_session is not None or not stored)) or (watched and not stored)):
                    self._replace_transient((key, request.epoch, (compact, surface, mask)))
                elif not stored and self._permanently_oversized(surface, compact, mask):
                    self._unstoreable.add(key)
            self._frame_errors.pop(key, None)
            self._notify_watched_frame(key, request.epoch, (compact, surface, mask))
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

    def _cancel_opening_group(self, error: Exception) -> None:
        group = self._opening_group
        if group is None:
            return
        self._opening_group = None
        for key, job in tuple(self._strip_queue.items()):
            if job.opening_group is group:
                job.cancelled = True
                del self._strip_queue[key]
        for job, _ in self._active_strips.values():
            if job.opening_group is group:
                job.cancelled = True
        group.cache.release_stream_plan(group.reservation)
        if not group.completed:
            self._notify_preload(group.generation, group.payload, error)

    def _complete_opening_group(self, group: _StripOpeningGroup) -> None:
        if group is not self._opening_group or group.remaining:
            return
        if not group.cache.are_frames_cached(group.keys):
            self._cancel_opening_group(PreloadCancelled("Opening runway did not publish every required frame"))
            return
        # Pinned speculative jobs may have published unclaimed, nonresident
        # cells. Adopt all of them only after the complete runway is protected.
        for key, (priority, tag) in group.promotions.items():
            group.cache.get_ready(key, resident=True, priority=priority, tag=tag)
        group.completed = True
        self._notify_preload(group.generation, group.payload, None)

    def release_opening_reservation(self, payload: object) -> None:
        """Release completed runway coverage after presentation owns the rolling plan."""
        with defer_image_disposal(), self._condition:
            group = self._opening_group
            if group is not None and group.payload == payload and group.completed:
                self._opening_group = None
                group.cache.release_stream_plan(group.reservation)

    def has_opening_reservation(self, payload: object) -> bool:
        with self._condition:
            group = self._opening_group
            return group is not None and group.payload == payload

    def opening_ready(self, payload: object) -> bool:
        with self._condition:
            group = self._opening_group
            return (group is not None and group.payload is payload and group.completed
                    and group.cache.are_frames_cached(group.keys))

    def _run_strip_job(self, job: _StripJob, session: DecodeSession | None = None) -> None:
        def is_current() -> bool:
            with defer_image_disposal(), self._condition:
                return self._strip_is_current(job)

        def can_start() -> bool:
            with defer_image_disposal(), self._condition:
                return self._strip_is_current(job) and (
                    job.frame is None or job.opening is not None or job.opening_group is not None
                    or job.pinned or job.urgent
                    or self._valid_strip_keys is None or job.key in self._valid_strip_keys
                )

        def on_decoded() -> None:
            with defer_image_disposal(), self._condition:
                if job.decoded:
                    return
                job.decoded = True
                if self._decoding_successor is job:
                    self._decoding_successor = None
                    self._condition.notify_all()
                if job.opening is not None:
                    self._stagger_next_strip = job.stagger_decode
                    self._condition.notify_all()
                if session is not None:
                    self._wake_strip_workers()

        def on_frame(identity: object, frame: RenderedFrame, surface: QImage) -> bool:
            if not job.decoded:
                on_decoded()
            return self._publish_strip_frame(job, identity, frame, surface)

        error = None
        decoded = False
        try:
            if not can_start():
                return
            with session.processing() if session is not None else nullcontext():
                if job.frame is None:
                    job.work()
                elif session is not None and self._reuse_shared_strip(job):
                    on_decoded()
                elif job.decoded_callback:
                    decoded = True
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
            if job.frame is not None and job.opening is None and job.opening_group is None:
                self._record_strip_error(job, error)
        finally:
            with defer_image_disposal(), self._condition:
                self._decode_bytes_used -= job.admitted_bytes
                _, barriers = self._active_strips.pop(id(job))
                if self._decoding_successor is job:
                    self._decoding_successor = None
                    self._condition.notify_all()
                self._complete_opening_strip(job, error)
                if decoded and not job.stagger_decode and error is None and self._strip_is_current(job):
                    samples = self._strip_latencies
                    if job.latency_class is not None:
                        samples = self._latency_classes.setdefault(job.latency_class, deque(maxlen=24))
                        self._latency_classes.move_to_end(job.latency_class)
                        if len(self._latency_classes) > 16:
                            self._latency_classes.popitem(last=False)
                    samples.append((monotonic() - job.queued_at) * 1000)
                group = job.opening_group
                if group is not None and group is self._opening_group:
                    group.remaining.discard(id(job))
                    if error is None and self._strip_is_current(job):
                        self._complete_opening_group(group)
                    else:
                        self._cancel_opening_group(error or PreloadCancelled("Opening runway target changed"))
                for barrier in barriers:
                    barrier.release()
                if session is not None and not self._closed:
                    self._wake_strip_workers()
                self._condition.notify_all()

    def _reuse_shared_strip(self, job: _StripJob) -> bool:
        request = job.frame
        assert request is not None
        if not job.frame_identities:
            return False
        with defer_image_disposal(), self._condition:
            if not self._strip_is_current(job):
                return True
            if job.opening is not None and job.opening.identity not in job.frame_identities:
                return False
            for identity in job.frame_identities:
                key = _surface_key(identity, request.scale_percent, request.screen_dpr, request.cap_to_native)
                ready = self.surface_cache.get_ready(
                    key, resident=request.resident, priority=request.priority, tag=request.tag,
                )
                if ready is None:
                    return False
                if job.opening is not None and job.opening.identity == identity:
                    self._replace_transient((key, request.epoch, ready))
                self._notify_watched_frame(key, request.epoch, ready)
        return True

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
        decoded_callback: bool | None = None,
        pinned: bool = False,
        urgent: bool = False,
        stagger_decode: bool = False,
        latency_class: object | None = None,
        speculative: object | None = None,
    ) -> _StripJob:
        request = _FrameRequest(
            scale_percent, screen_dpr, self.surface_cache.epoch, resident, self._target_version,
            priority=priority, tag=tag, cap_to_native=cap_to_native,
        )
        return _StripJob(
            dedupe_key, batch_work, self._generation, request,
            surface_bytes=surface_bytes, decode_bytes=decode_bytes, frame_identities=frame_identities,
            stream_publish=stream_publish,
            decoded_callback=stagger_decode if decoded_callback is None else decoded_callback,
            stagger_decode=stagger_decode, pinned=pinned, urgent=urgent,
            latency_class=latency_class, speculative=speculative,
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
        decoded_callback: bool | None = None,
        latency_class: object | None = None,
    ) -> int:
        """Join a matching prefetch or decode the opening on the priority worker."""
        with defer_image_disposal(), self._condition:
            if self._closed:
                return self._generation
            self._retarget(scale_percent, screen_dpr, cap_to_native=cap_to_native)
            self._cancel_frame_opening()
            self._cancel_opening_group(PreloadCancelled("Opening runway superseded"))
            new_job = self._new_strip_job(
                dedupe_key, batch_work, scale_percent, screen_dpr,
                resident=resident, priority=priority, tag=tag, decode_bytes=decode_bytes,
                surface_bytes=surface_bytes, frame_identities=frame_identities,
                stream_publish=True, cap_to_native=cap_to_native, stagger_decode=stagger_decode,
                decoded_callback=decoded_callback, latency_class=latency_class,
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
            if opening_identity is not None and self.are_frames_cached(
                frame_identities, scale_percent, screen_dpr, cap_to_native=cap_to_native
            ):
                ready = self.surface_cache.get_ready(key, resident=resident, priority=priority, tag=tag)
                if ready is not None:
                    if self._decode_session is not None:
                        self._replace_transient((key, self.surface_cache.epoch, ready))
                    self._condition.notify_all()
                    self._notify_preload(self._generation, payload, None)
                    return self._generation
            job = existing if existing is not None else new_job
            job.speculative = None
            job.opening = _StripOpening(payload, opening_identity)
            self._opening_strip = job
            if existing is None:
                self._enqueue_strip_job(job)
            else:
                self._wake_worker()
            return self._generation

    def request_opening_strip_batches(
        self,
        batches: Collection[tuple[object, Callable[..., object], dict]],
        payload: object,
        scale_percent: int,
        screen_dpr: float,
        *,
        cap_to_native: bool = False,
    ) -> int:
        """Reserve and request all authored opening cells as one transaction."""
        with defer_image_disposal(), self._condition:
            if self._closed:
                return self._generation
            self._retarget(scale_percent, screen_dpr, cap_to_native=cap_to_native)
            self._cancel_opening_locked()
            self._cancel_strip_jobs()
            jobs = []
            plan: dict[object, int] = {}
            for dedupe_key, work, options in batches:
                config = dict(
                    resident=False, priority=0, tag=None, decode_bytes=0, surface_bytes=0,
                    frame_identities=(), stream_publish=True, decoded_callback=True,
                )
                config.update(options)
                config["cap_to_native"] = cap_to_native
                job = self._new_strip_job(dedupe_key, work, scale_percent, screen_dpr, **config)
                cells = tuple(dict.fromkeys(job.frame_identities))
                if cells:
                    per_cell = max(1, math.ceil(job.surface_bytes / len(cells)))
                    for identity in cells:
                        plan[identity] = max(plan.get(identity, 0), per_cell)
                    jobs.append(job)
            keys = tuple(_surface_key(identity, scale_percent, screen_dpr, cap_to_native) for identity in plan)
            group = _StripOpeningGroup(payload, self._generation, self.surface_cache, keys)
            self._opening_group = group
            if not group.cache.reserve_stream_plan(
                group.reservation, plan, scale_percent, screen_dpr, cap_to_native=cap_to_native
            ):
                self._cancel_opening_group(OpeningBudgetExceeded("Opening runway exceeds the available surface budget"))
                self._wake_strip_workers()
                return self._generation
            for job in jobs:
                row = tuple(_surface_key(identity, scale_percent, screen_dpr, cap_to_native)
                            for identity in job.frame_identities)
                if job.frame is not None and job.frame.resident:
                    group.promotions.update(dict.fromkeys(row, (job.frame.priority, job.frame.tag)))
                if group.cache.are_frames_cached(row):
                    continue
                if job.decode_bytes > self.decode_budget_bytes:
                    self._cancel_opening_group(OpeningBudgetExceeded("Opening strip exceeds the available decode budget"))
                    self._wake_strip_workers()
                    return self._generation
                existing = self._matching_strip_job(job.key, job.frame)
                if (existing is not None and existing.pinned
                        and set(job.frame_identities).issubset(existing.frame_identities)):
                    # A prefetch may already be inside WebP decoding. Adopt its
                    # publication and completion under the same condition lock.
                    job = existing
                job.speculative = None
                job.opening_group = group
                group.remaining.add(id(job))
                if id(job) not in self._active_strips:
                    self._strip_queue[job.key] = job
            self._complete_opening_group(group)
            self._wake_strip_workers()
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
        decoded_callback: bool | None = None,
        latency_class: object | None = None,
        speculative: object | None = None,
        idle_prefetch: bool = False,
    ) -> bool:
        """Decode a row strip and stream-prescale its frames directly into SurfaceCache."""
        with defer_image_disposal(), self._condition:
            if self._closed:
                return False
            if pinned and self._target is not None and self._target[:2] == (scale_percent, round(screen_dpr * 1000)):
                # Background work (including return-idle during a capped wide
                # spell) must not retarget the active owner or its watch.
                pass
            elif speculative is not None and self._target is not None:
                return False
            else:
                self._retarget(scale_percent, screen_dpr, cap_to_native=cap_to_native)
            job = self._new_strip_job(
                dedupe_key, batch_work, scale_percent, screen_dpr,
                resident=resident, priority=priority, tag=tag, decode_bytes=decode_bytes,
                surface_bytes=surface_bytes, frame_identities=frame_identities,
                stream_publish=stream_publish, cap_to_native=cap_to_native, pinned=pinned,
                urgent=urgent, stagger_decode=stagger_decode, decoded_callback=decoded_callback,
                latency_class=latency_class, speculative=speculative,
            )
            job.idle_prefetch = idle_prefetch
            existing = self._matching_strip_job(dedupe_key, job.frame)
            if existing is not None:
                if speculative is not None:
                    return True
                existing.speculative = None
                promoted = existing.idle_prefetch and (not idle_prefetch or pinned and not existing.pinned)
                existing.idle_prefetch &= idle_prefetch
                existing.pinned |= pinned
                if urgent and not existing.urgent and existing.opening is None:
                    existing.urgent = True
                    self._wake_worker()
                elif promoted:
                    self._wake_strip_workers()
                return True
            self._enqueue_strip_job(job)
            return self._strip_queue.get(job.key) is job

    def cancel_speculative(self, token: object) -> None:
        """Retire only unclaimed click work. A real request clears the token."""
        with defer_image_disposal(), self._condition:
            for key, job in tuple(self._strip_queue.items()):
                if job.speculative is token:
                    del self._strip_queue[key]
            for job, _ in self._active_strips.values():
                if job.speculative is token:
                    job.cancelled = True
            if not self._closed:
                self._wake_strip_workers()
            self._condition.notify_all()

    def _enqueue_strip_job(self, job: _StripJob) -> None:
        self._strip_queue[job.key] = job
        if len(self._strip_queue) > _MAX_STRIP_QUEUE:
            # Keep the opening, the urgent playhead, and the pinned next phase ahead of lookahead.
            for drop_key in reversed(self._strip_queue):
                candidate = self._strip_queue[drop_key]
                if (candidate.opening is None and candidate.opening_group is None
                        and not candidate.urgent and not candidate.pinned):
                    del self._strip_queue[drop_key]
                    break
            else:
                for drop_key in reversed(self._strip_queue):
                    if (self._strip_queue[drop_key].opening is None
                            and self._strip_queue[drop_key].opening_group is None):
                        del self._strip_queue[drop_key]
                        break
        if job.opening is not None or job.urgent:
            self._wake_worker()
        else:
            self._wake_strip_workers()

    def prune_strip_batches(self, valid_keys: Collection[object]) -> None:
        """Drop queued/waiting strip batches that have fallen behind the playhead horizon."""
        valid = set(valid_keys)
        with defer_image_disposal(), self._condition:
            if self._closed:
                return
            self._valid_strip_keys = valid
            removed = False
            for key, job in tuple(self._strip_queue.items()):
                if (job.frame is not None and job.opening is None and job.opening_group is None
                        and not job.pinned and key not in valid):
                    del self._strip_queue[key]
                    removed = True
            if removed:
                self._wake_strip_workers()
                self._condition.notify_all()

    def inflight_strip_bytes(self) -> int:
        """Return total surface bytes of active and queued strips for the current target."""
        with defer_image_disposal(), self._condition:
            return sum(
                job.surface_bytes
                for job in (*self._strip_queue.values(), *(job for job, _ in self._active_strips.values()))
                if self._strip_is_current(job)
            )

    def retarget(
        self, scale_percent: int, screen_dpr: float, *, cap_to_native: bool = False,
        preserve_alternate_cap: bool = False,
    ) -> None:
        """Drop work for obsolete display sizes and demote stale resident loops."""
        with defer_image_disposal(), self._condition:
            target = scale_percent, round(screen_dpr * 1000), cap_to_native
            if preserve_alternate_cap and self._target is not None and self._target[:2] == target[:2]:
                self._target = target
                return
            self._retarget(scale_percent, screen_dpr, cap_to_native=cap_to_native)

    def _retarget(self, scale_percent: int, screen_dpr: float, *, cap_to_native: bool) -> None:
        target = scale_percent, round(screen_dpr * 1000), cap_to_native
        if target == self._target:
            return
        self._target = target
        self._target_version += 1
        self._reset_strip_stagger()
        self._reset_watch()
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
        self._cancel_opening_group(PreloadCancelled("Opening runway target changed"))
        self._replace_transient(None)
        self._strip_latencies.clear()
        self._latency_classes.clear()
        self._frame_errors.clear()
        self._unstoreable.clear()
        self._valid_strip_keys = None
        self.surface_cache.demote_resident_except(
            scale_percent=scale_percent, screen_dpr=screen_dpr, cap_to_native=cap_to_native
        )
        if self._decode_session is not None:
            self._wake_strip_workers()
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
            if (job is not keep and job.opening is None and job.opening_group is None
                    and (job.cancelled or not job.pinned)):
                del self._strip_queue[key]
        for job, _ in self._active_strips.values():
            if job is not keep and job.opening is None and job.opening_group is None and not job.pinned:
                job.cancelled = True
        if self._opening_strip is None:
            self._stagger_next_strip = False
        if self._decoding_successor is not None and self._decoding_successor.cancelled:
            self._decoding_successor = None
        self._unstoreable.clear()
        self._valid_strip_keys = None

    def cancel_strip_work(self) -> None:
        """Discard stale lookahead while preserving opening and pinned next-phase work."""
        with defer_image_disposal(), self._condition:
            if self._closed:
                return
            self._cancel_strip_jobs()
            self._wake_strip_workers()
            self._condition.notify_all()

    def prune_frames(
        self, valid_identities: Collection[object], scale_percent: int, screen_dpr: float,
        *, cap_to_native: bool = False,
    ) -> None:
        """Discard queued frame prescale jobs that have fallen behind the playhead."""
        valid = {
            _surface_key(identity, scale_percent, screen_dpr, cap_to_native) for identity in valid_identities
        }
        with defer_image_disposal(), self._condition:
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
        idle_lookahead: bool = False,
    ) -> None:
        key = _surface_key(identity, scale_percent, screen_dpr, cap_to_native)
        with defer_image_disposal(), self._condition:
            if self._closed:
                return
            if idle_lookahead:
                # Warming the idle sheet must never cancel an opening or
                # displace a request for the next foreground animation.
                if self._target != key[1:] or len(self._lookahead) >= _MAX_LOOKAHEAD:
                    return
            else:
                self._retarget(scale_percent, screen_dpr, cap_to_native=cap_to_native)
            epoch = self.surface_cache.epoch
            if self.surface_cache.contains_ready_key(key):
                self._notify_watched_frame(key, epoch)
                return
            if self._transient is not None and self._transient[:2] == (key, epoch):
                self._notify_watched_frame(key, epoch)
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
                if urgent:
                    active_job.urgent = True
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
        with defer_image_disposal(), self._condition:
            return key in self._frame_errors or key in self._unstoreable

    def ready_frame(
        self, identity: object, scale_percent: int, screen_dpr: float, *,
        cap_to_native: bool = False, resident: bool = False, priority: int = 0, tag: object = None,
    ) -> _ReadyFrame | None:
        key = _surface_key(identity, scale_percent, screen_dpr, cap_to_native)
        ready = self.surface_cache.get_ready(key, resident=resident, priority=priority, tag=tag)
        if ready is not None:
            return ready
        with defer_image_disposal(), self._condition:
            if self._transient is not None and self._transient[:2] == (key, self.surface_cache.epoch):
                return self._transient[2]
            error = self._frame_errors.pop(key, None)
        if error is not None:
            raise error
        return None

    def are_frames_cached(
        self, identities: Collection[object], scale_percent: int, screen_dpr: float, *,
        cap_to_native: bool = False,
    ) -> bool:
        """Probe all requested ready frames under one cache lock."""
        keys = tuple(_surface_key(identity, scale_percent, screen_dpr, cap_to_native) for identity in identities)
        return self.surface_cache.are_frames_cached(keys)

    def cached_frame(
        self, identity: object, scale_percent: int, screen_dpr: float, *, cap_to_native: bool = False,
    ) -> _ReadyFrame | None:
        return self.surface_cache.cached_frame(_surface_key(identity, scale_percent, screen_dpr, cap_to_native))

    def watch_frame(
        self, identity: object, scale_percent: int, screen_dpr: float, *, cap_to_native: bool = False,
        retain_for: object | None = None,
    ) -> None:
        """Notify once when the latest requested surface is ready for presentation."""
        key = _surface_key(identity, scale_percent, screen_dpr, cap_to_native)
        with defer_image_disposal(), self._condition:
            if self._closed:
                return
            epoch = self.surface_cache.epoch
            self._reset_watch()
            self._watch_owner = retain_for
            self._watched_frame = key, epoch
            self._notify_watched_frame(key, epoch)

    def _reset_watch(self) -> None:
        self._watched_frame = self._watch_owner = None
        if self._watch_delivery is not None:
            _discard_pixels(self._watch_delivery)
            self._watch_delivery = None

    def take_watched_frame(self, owner: object, key: _SurfaceKey, *, cancel: bool = False) -> _ReadyFrame | None:
        """Consume one display refresh. A late consumer cannot clear a newer watch."""
        with defer_image_disposal(), self._condition:
            if self._watch_owner is not owner:
                return None
            delivery = self._watch_delivery
            if delivery is None and not cancel:
                return None
            self._reset_watch()
            if delivery is not None and delivery[:3] == (self._generation, key, self.surface_cache.epoch):
                if self._transient is not None and self._transient[:2] == delivery[1:3]:
                    self._replace_transient(None)
                if not cancel:
                    return delivery[3]
            return None

    def _notify_watched_frame(self, key: _SurfaceKey, epoch: int, ready: _ReadyFrame | None = None) -> None:
        if self._watched_frame != (key, epoch) or self.surface_cache.epoch != epoch:
            return
        if ready is None or self._watch_owner is None:
            ready = self.surface_cache.cached_frame(key)
            if ready is None and self._transient is not None and self._transient[:2] == (key, epoch):
                ready = self._transient[2]
        if ready is None:
            return
        if self._watch_owner is not None:
            self._watch_delivery = self._generation, key, epoch, ready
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
        with defer_image_disposal(), self._condition:
            self._cancel_opening_locked()
            self._wake_strip_workers()
            self._condition.notify_all()

    def _cancel_opening_locked(self) -> None:
        self._cancel_frame_opening()
        self._cancel_opening_group(PreloadCancelled("Opening runway superseded"))
        self._reset_strip_stagger()
        job = self._opening_strip
        if job is not None:
            if self._strip_queue.get(job.key) is job:
                del self._strip_queue[job.key]
            job.cancelled = True
            self._complete_opening_strip(job, PreloadCancelled("Opening strip superseded"))

    def cancel(self) -> int:
        """Discard queued requests and invalidate delivery from the active job."""
        with defer_image_disposal(), self._condition:
            if not self._closed:
                self._invalidate()
            return self._generation

    def detach(self) -> threading.Event | None:
        """Invalidate work immediately and return a barrier covering all active workers."""
        with defer_image_disposal(), self._condition:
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
        self._replace_transient(None)
        self._reset_watch()
        self._frame_errors.clear()
        self._unstoreable.clear()
        self._valid_strip_keys = None
        if self._opening_strip is not None:
            self._complete_opening_strip(self._opening_strip, PreloadCancelled("Opening strip superseded"))
        self._cancel_opening_group(PreloadCancelled("Opening runway superseded"))
        if self._decode_session is not None:
            self._wake_strip_workers()
        if pending is not None:
            self._notify_preload(generation, pending.payload, PreloadCancelled("Opening frame superseded"))
        self._condition.notify_all()

    def shutdown(self, *, deadline: float | None = None) -> None:
        with defer_image_disposal(), self._condition:
            if self._closed:
                return
            self._closed = True
            self._invalidate()
            self.surface_cache.clear()
            self._condition.notify_all()
            threads = [t for t in (self._thread, *self._strip_threads) if t is not None and t.is_alive()]
        if deadline is None:
            deadline = monotonic() + 0.3
        for thread in threads:
            thread.join(timeout=max(0.0, deadline - monotonic()))

    def _next_job(self) -> _Job:
        if self._opening is not None:
            job, self._opening = self._opening, None
            return job
        if self._urgent:
            return self._urgent.popitem(last=False)[1]
        return self._lookahead.popitem(last=False)[1]

    def _run_shared_ordinary(self) -> None:
        with defer_image_disposal(), self._condition:
            session = self._decode_session
            if self._closed or session is None:
                return
            if self._opening or self._urgent or self._lookahead:
                job, generation = self._next_job(), self._generation
                barriers: list[_DetachBarrier] = []
                self._active = generation, job, barriers
            else:
                return
        self._run_job(job, generation, barriers, session)
        with defer_image_disposal(), self._condition:
            if not self._closed and (self._opening or self._urgent or self._lookahead):
                self._wake_worker()

    def _run_shared_strip(self, submission: tuple[_StripJob, int], session: DecodeSession) -> None:
        job = submission[0]
        claimed = False
        try:
            with defer_image_disposal(), self._condition:
                if self._shared_strip_submission is not submission or self._decode_session is not session:
                    return
                self._shared_strip_submission = None
                if self._closed or self._strip_queue.get(job.key) is not job:
                    return
                self._claim_strip_job(job)
                claimed = True
                self._wake_strip_workers()
        finally:
            if claimed:
                self._run_strip_job(job, session)

    def _worker_loop(self) -> None:
        while True:
            with defer_image_disposal(), self._condition:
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
        if (opening is not None and self._strip_queue.get(opening.key) is opening
                and self._local_strip_can_admit(opening)):
            return opening
        if opening is not None and not opening.decoded:
            return None
        if self._decode_session is not None:
            grouped = next((job for job in self._strip_queue.values() if job.opening_group is not None), None)
            if grouped is not None:
                return grouped
        return next((job for job in self._strip_queue.values() if job.urgent and self._local_strip_can_admit(job)), None)

    def _next_lookahead_strip(self) -> _StripJob | None:
        opening = self._opening_strip
        # Leave the second worker idle during the first successor's WebP read.
        if self._decoding_successor is not None or (opening is not None and not opening.decoded):
            return None
        # On a shared lane, a burst of large idle WebPs can occupy every
        # decoder just as the user starts a different action. Keep the full
        # queue and resume on decode completion, before scaling finishes.
        filling_idle = (self._decode_session is not None and len(self._active_strips) >= 2
                        and sum(not active.decoded for active, _ in self._active_strips.values()) >= 2)
        for job in self._strip_queue.values():
            if job.urgent or not self._local_strip_can_admit(job):
                continue
            if (filling_idle and job.idle_prefetch and not job.pinned
                    and monotonic() - job.queued_at < _IDLE_PREFETCH_GRACE_SECONDS):
                continue
            return job
        return None

    def _local_strip_can_admit(self, job: _StripJob) -> bool:
        if self._decode_session is not None:
            return True
        if (self._decode_bytes_used and max(0, job.decode_bytes) + self._decode_bytes_used > self._decode_budget_bytes):
            return False
        if job.frame is None:
            return True
        active_rows = sum(active.frame is not None for active, _ in self._active_strips.values())
        return active_rows < self._max_strip_workers

    def _claim_strip_job(self, job: _StripJob) -> None:
        del self._strip_queue[job.key]
        self._active_strips[id(job)] = job, []
        if self._decode_session is None:
            job.admitted_bytes = max(0, job.decode_bytes)
            self._decode_bytes_used += job.admitted_bytes
        if self._stagger_next_strip and job.stagger_decode and job.opening is None and not job.urgent:
            self._stagger_next_strip = False
            self._decoding_successor = job

    def _strip_worker_loop(self) -> None:
        while True:
            with defer_image_disposal(), self._condition:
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

    def _run_job(
        self, job: _Job, generation: int, barriers: list[_DetachBarrier], session: DecodeSession | None = None,
    ) -> None:
        ready = None
        error = None
        try:
            with session.processing() if session is not None else nullcontext():
                request = job.frame
                cache = session.surface_cache if session is not None else self.surface_cache
                if session is not None and request is not None and job.key is not None:
                    ready = cache.get_ready(job.key, resident=request.resident, priority=request.priority, tag=request.tag)
                if ready is None:
                    result = job.work()
                    if not job.cancelled and request is not None and result is not None:
                        scale, dpr, cap = request.scale_percent, request.screen_dpr, request.cap_to_native
                        if isinstance(result, tuple):
                            frame, surface = result
                        else:
                            frame = result
                            surface = cache.get(frame.identity, scale, dpr, cap_to_native=cap)
                            if surface is None:
                                surface = scale_surface(frame, scale, dpr, cap_to_native=cap)
                        if not surface.isNull():
                            mask = window_mask_image(frame, surface, scale, dpr) if self._prepare_window_mask else None
                            compact = compact_rendered_frame(frame, surface, scale, dpr, cap_to_native=cap)
                            ready = compact, surface, mask
        except Exception as exc:
            error = self._strip_error(exc)
        finally:
            with defer_image_disposal(), self._condition:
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
        if error is not None and not isinstance(error, DecodeBudgetBusy):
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
        if self._decode_session is not None and job.publish and request.epoch == self.surface_cache.epoch:
            self._replace_transient((key, request.epoch, ready))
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
            if job.urgent or job.publish or self._watched_frame == (key, request.epoch):
                self._replace_transient((key, request.epoch, ready))
            elif self._permanently_oversized(surface, frame, mask):
                self._unstoreable.add(key)
        self._notify_watched_frame(key, request.epoch, ready)

    def _permanently_oversized(self, surface: QImage, frame: RenderedFrame, mask: QImage | None) -> bool:
        return self._decode_session is None or _surface_entry_bytes(surface, frame, mask) > self.surface_cache.max_bytes
