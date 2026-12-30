"""Keep a complete, pixel-aligned idle loop on the Windows compositor.

Each cell comes from the normal BGRA renderer, either during playback or
from a bounded read-ahead pass. The UI thread owns the timeline, input and
every action transition. DWM can keep displaying the loop while it is busy.
"""

from __future__ import annotations

from bisect import bisect_right
from contextlib import AbstractContextManager, contextmanager
import ctypes as C
from ctypes import wintypes
from dataclasses import dataclass, replace
from itertools import accumulate
import math
from threading import Lock
from time import perf_counter_ns
from typing import TYPE_CHECKING
from weakref import WeakSet

from ._video_native import (
    GUID, HRESULT, PTR, UINT, check_hr, com_call, d3d11_function, query_interface, release,
)
from .hardware_capabilities import _AdapterDesc1

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtGui import QImage

    from ._dcomp_presenter import DCompPresenter
    from ._idle_primer import IdlePrimer, StripPrimer
    from ._mf_video_decoder import CompactHitmask
    from .models import AnimationSpec, RenderedFrame, VideoAtlasDefinition


_SURFACE = GUID.from_str("cafcb56c-6ac3-4889-bf47-9e23bbd260ec")
_TEXTURE = GUID.from_str("6f15aaf2-d208-4e89-9ab4-489535d34f9c")
_ADAPTER3 = GUID.from_str("645967a4-1392-4310-a798-8053ce3e93fd")
_BGRA8 = 87
_PREMULTIPLIED = 1
_MIB = 1024 * 1024
_MAX_TEXTURE = 16384
# Only the updated rectangle needs a D3D11 texture. A virtual surface can
# span multiple textures. Keep coordinates small and capacity budgeted.
_MAX_SHEET = 65536
_reservations: WeakSet[IdleAtlas] = WeakSet()  # All presenters belong to the Qt thread.
_native_track = d3d11_function(
    "dc_idle_track_v1", PTR, C.c_int64, C.c_double, UINT, C.POINTER(C.c_double), C.POINTER(C.c_float),
)
_native_repeat = d3d11_function(
    "dc_repeat_track_v1", PTR, C.c_int64, C.c_double, UINT, C.POINTER(C.c_double), C.POINTER(C.c_float), UINT,
)
_native_rate = d3d11_function(
    "dc_rate_track_v1", PTR, C.c_int64, C.c_double, UINT, C.POINTER(C.c_double), C.POINTER(C.c_float), C.c_double,
)
_native_clip = d3d11_function(
    "dc_clip_track_v1", PTR, C.c_int64, C.c_double, UINT, C.POINTER(C.c_double), C.POINTER(C.c_float),
)
_native_opening = d3d11_function(
    "dc_opening_track_v1", PTR, C.c_double, UINT, C.POINTER(C.c_double), C.POINTER(C.c_float),
)
_native_copy = d3d11_function("dc_copy_cell_v1", PTR, PTR, PTR, C.POINTER(wintypes.RECT))
_native_alpha = d3d11_function("dc_idle_alpha_v1", PTR, UINT, PTR, UINT, UINT, UINT)


def native_idle_available() -> bool:
    """Report the optional DLL exports independently of device availability."""
    return _native_track is not None and _native_alpha is not None


@dataclass(frozen=True, slots=True)
class IdleClock:
    origin_ms: float
    stretch: float
    wall_ms: int
    sampled_ns: int
    start_on_commit: bool = False

    @property
    def start_ns(self) -> int:
        return self.sampled_ns - round((self.wall_ms - self.origin_ms) * 1_000_000)

    def begin_ticks(self, period: float, *, repeat: bool = True) -> int:
        """Use the current cycle, with both time bases sampled together.

        A context switch while ctypes has released the GIL must not permanently
        shift the loop relative to the hit mask and the application timeline.
        """
        ticks, frequency = C.c_int64(), C.c_int64()
        kernel = C.windll.kernel32
        if not kernel.QueryPerformanceFrequency(C.byref(frequency)) or frequency.value <= 0:
            raise OSError("Performance counter unavailable")
        cycle = round(period * 1_000_000_000)
        for _ in range(3):
            before = perf_counter_ns()
            if not kernel.QueryPerformanceCounter(C.byref(ticks)):
                raise OSError("Performance counter unavailable")
            after = perf_counter_ns()
            if after - before < 1_000_000:
                phase = (before + after) // 2 - self.start_ns
                if repeat:
                    phase %= cycle
                return ticks.value - round(phase * frequency.value / 1_000_000_000)
        raise OSError("Could not synchronize the compositor clock")


@dataclass(frozen=True, slots=True)
class _RateChange:
    """Preserve the cells already in flight, then join the new clock once."""

    first: int
    boundaries: tuple[int, ...]

    def ordinal(self, now: int) -> int:
        return self.first + max(0, bisect_right(self.boundaries, now) - 1)

    def steps(self, spec: AnimationSpec, clock: IdleClock):
        # The final boundary is the first unmodified cell. Append a whole
        # cycle there. Only that cycle is repeated by the compositor.
        start = self.boundaries[0]
        for i, point in enumerate(self.boundaries[:-1]):
            yield (point - start) / 1e9, (self.first + i) % spec.frame_count
        point = self.boundaries[-1]
        first = self.first + len(self.boundaries) - 1
        durations = spec.durations
        for i in range(spec.frame_count):
            idx = (first + i) % spec.frame_count
            yield (point - start) / 1e9, idx
            point += round(durations[idx] * clock.stretch * 1e6)


def _change_rate(spec: AnimationSpec, previous: _RateChange | None, old: IdleClock, new: IdleClock,
                 *, switching: bool = False) -> _RateChange | None:
    now = perf_counter_ns()
    old_start, new_start = old.start_ns, new.start_ns
    count = spec.frame_count
    starts = tuple(accumulate(spec.durations, initial=0))
    if now < old_start or count < 2:
        return None

    def source(ordinal: int) -> int:
        cycle, index = divmod(ordinal, count)
        return cycle * starts[-1] + starts[index]

    def old_time(ordinal: int) -> int:
        if previous is not None and 0 <= ordinal - previous.first < len(previous.boundaries):
            return previous.boundaries[ordinal - previous.first]
        return old_start + round(source(ordinal) * old.stretch * 1e6)

    def new_time(ordinal: int) -> int:
        return new_start + round(source(ordinal) * new.stretch * 1e6)

    if previous is not None and now < previous.boundaries[-1]:
        first = previous.ordinal(now)
    else:
        cycle, phase = divmod(int((now - old_start) / (old.stretch * 1e6)), starts[-1])
        first = cycle * count + bisect_right(starts, phase) - 1
    # DWM can still have several frames of the old track queued when it
    # accepts this commit. The replacement starts with identical boundaries.
    stamps = [old_time(first)]
    # An in-flight decoder transfer can queue several more frames than
    # a regular speed edit. Keep both tracks identical across that window.
    overlap = 296_000_000 if switching else 36_000_000
    while stamps[-1] < now + overlap and len(stamps) < 128:
        stamps.append(old_time(first + len(stamps)))
    goal = new_time(first + len(stamps) - 1)
    delta = stamps[-1] - goal
    # Check for a restart at the sample. A long overlap itself can
    # produce a large phase difference between two continuous clocks.
    if abs(now - new_start - round((now - old_start) * new.stretch / old.stretch)) > 125_000_000:
        return None
    span = max(320_000_000, abs(delta) * 6)
    while len(stamps) < 512:
        target = new_time(first + len(stamps))
        remaining = goal + span - target
        if remaining <= 0:
            stamps.append(target)
            return _RateChange(first, tuple(stamps))
        stamps.append(target + round(delta * remaining / span))
    return None


@dataclass(frozen=True, slots=True)
class IdlePose:
    frame: RenderedFrame
    video: VideoAtlasDefinition | None
    mask: CompactHitmask | None
    first: int
    spec: AnimationSpec
    size: tuple[int, int]
    # An opening pose can be committed before its playback clock starts.
    clock: IdleClock | None
    prime: Callable[[IdlePose, IdleAtlas], IdlePrimer | StripPrimer | None] | None = None
    opacity: float = 1.0
    hit_image: QImage | None = None

    @property
    def index(self) -> int:
        return self.frame.identity[3]

    @property
    def key(self) -> tuple[object, ...]:
        return (self.frame.identity[:3], self.frame.canonical_x_flipped, self.first, self.size)


def _layout(size: tuple[int, int], count: int) -> tuple[int, int, int] | None:
    """Choose a compact sheet with a transparent texel between adjacent cells."""
    width, height = size
    if min(width, height) < 1 or max(width, height) > _MAX_TEXTURE or not 2 <= count <= 512:
        return None
    pitch, stride = width + 2, height + 2
    best = None
    for columns in range(1, min(count, _MAX_SHEET // pitch) + 1):
        w = columns * pitch
        h = ((count + columns - 1) // columns) * stride
        if h > _MAX_SHEET:
            continue
        tiles = ((w + 255) // 256) * ((h + 255) // 256)
        # Prefer the smaller coordinate range for ordinary sizes.
        candidate = max(w, h) > _MAX_TEXTURE, tiles, abs(w - h), columns, w, h
        if best is None or candidate < best:
            best = candidate
    return best[-3:] if best is not None else None


def _call(ptr: PTR, slot: int, name: str, types: tuple = (), *args) -> None:
    check_hr(com_call(ptr, slot, HRESULT, types, *args), name)


def _make(ptr: PTR, slot: int, name: str, types: tuple = (), *args) -> PTR:
    result = PTR()
    _call(ptr, slot, name, types + (PTR,), *args, C.byref(result))
    if not result:
        raise OSError(f"{name} returned a null interface")
    return result


def _can_reserve(adapter: PTR, cost: int, *, paired: bool = False) -> bool:
    """Check this adapter's live budget before growing a loop on any pet."""
    adapter3 = query_interface(adapter, _ADAPTER3, "QueryInterface(IDXGIAdapter3)")
    try:
        # The default adapter probe may still be running during WebP startup.
        # Use the device that will actually own this allocation.
        desc = _AdapterDesc1()
        _call(adapter3, 10, "GetDesc1", (PTR,), C.byref(desc))
        dedicated = desc.dedicated_video_memory
        # A movement asset can hold two independently shaded orientations.
        # Account for both and keep the live DXGI headroom check for all pets.
        cap = dedicated // 4
        if paired or any(getattr(a, "reverse_start", 0) for a in _reservations):
            cap = dedicated * 2 // 5
        if cost > dedicated // 5:
            return False
        if paired:
            cost *= 2
        if cost + sum(a.reserved for a in _reservations) > cap:
            return False
        info = (C.c_uint64 * 4)()
        _call(adapter3, 14, "QueryVideoMemoryInfo", (UINT, UINT, PTR), 0, 0, C.byref(info))
        budget, used = info[:2]
        return budget - used >= cost + max(512 * _MIB, budget // 5)
    finally:
        release(adapter3)


class _FrameStatistics(C.Structure):
    """DCOMPOSITION_FRAME_STATISTICS, in performance-counter ticks."""

    _fields_ = [
        ("last", C.c_int64), ("numerator", UINT), ("denominator", UINT),
        ("current", C.c_int64), ("frequency", C.c_int64), ("next", C.c_int64),
    ]


def _estimated_start_ns(device: PTR) -> int | None:
    """Estimate when the compositor will start the relative first segment."""
    stats = _FrameStatistics()
    before = perf_counter_ns()
    try:
        _call(device, 5, "GetFrameStatistics", (PTR,), C.byref(stats))
    except OSError:
        return None
    after = perf_counter_ns()
    if stats.frequency <= 0 or stats.numerator <= 0 or stats.denominator <= 0 or after - before >= 1_000_000:
        return None
    delta = round((stats.next - stats.current) * 1e9 / stats.frequency)
    if not 0 < delta <= min(40_000_000, 3_000_000_000 * stats.denominator / stats.numerator):
        return None
    return (before + after) // 2 + delta


def _repeat_group(period: float, count: int) -> int:
    """Keep a short repeat that improves the quantized period by at least 2x."""
    ticks = period * 1024
    if _native_repeat is None or ticks.is_integer():
        return 1

    def residual(n):
        return abs(n * ticks - round(n * ticks)) / n

    best = min(range(1, min(5, 1024 // count) + 1), key=residual)
    return best if residual(best) < residual(1) / 2 else 1


def _animation(device: PTR, steps, period: float, begin: int | None, *, repeat: bool = True,
               lead: float = 0.0, group: int = 1) -> PTR:
    animation = _make(device, 25, "CreateAnimation")
    try:
        native = _native_rate if lead else _native_track if repeat else _native_clip
        if group > 1:
            native = _native_repeat
        if begin is None:
            assert not repeat and not lead and group == 1
            native = _native_opening
        if native is not None:
            times, offsets = zip(*steps, strict=True)
            count = len(times)
            args = (period, count, (C.c_double * count)(*times), (C.c_float * count)(*offsets))
            if begin is not None:
                args = (begin, *args)
            if group > 1 or lead:
                args += (group if group > 1 else lead,)
            check_hr(native(animation, *args), "Build idle animation")
            return animation
        if begin is not None:
            _call(animation, 4, "SetAbsoluteBeginTime", (C.c_int64,), begin)
        last = None
        for seconds, value in steps:
            if value != last:
                # A constant cubic holds the exact pixel offset for the authored
                # duration. Interpolating between cells would expose other poses.
                _call(animation, 5, "AddCubic", (C.c_double,) + (C.c_float,) * 4, seconds, -value, 0, 0, 0)
                last = value
        if repeat:
            _call(animation, 7, "AddRepeat", (C.c_double, C.c_double), lead + period, period)
        else:
            _call(animation, 8, "End", (C.c_double, C.c_float), period, -last)
        return animation
    except BaseException:
        release(animation)
        raise


def _surface_cost(width: int, height: int) -> int:
    # Include tile alignment and compositor overhead in the reservation.
    return math.ceil(width / 256) * math.ceil(height / 256) * 256 * 256 * 5


class IdleAtlas:
    """GPU cells and their click masks, published together at a safe boundary."""

    def __init__(self, pose: IdlePose, device: PTR, adapter: PTR, *,
                 draw_lock: AbstractContextManager | None = None, paired: bool = False,
                 scaled_by: DCompPresenter | None = None) -> None:
        self._draw_lock = draw_lock or Lock()
        self.video = pose.video
        self.spec = pose.spec
        self.key = pose.key
        self.first = pose.first
        self.size = pose.size
        self._mask_size = self.size if pose.hit_image is None else pose.hit_image.size().toTuple()
        self.pitch, self.stride = self.size[0] + 2, self.size[1] + 2
        self.surface = PTR()
        self._cells: list[PTR] = []
        self.visual = PTR()
        self.clock: IdleClock | None = None
        self._refresh_ns = 0
        self._rate: _RateChange | None = None
        self.mask: CompactHitmask | None = None
        self._alpha: dict[int, QImage] = {}
        self.retired = False
        self.decoder_until = 0.0
        self._held: int | None = None
        self.captured: set[int] = set()
        self.pending = 0
        self.through = 0
        self.primer: IdlePrimer | StripPrimer | None = None
        self.prime_pending = True
        self.preview = None
        self.preview_return: IdleAtlas | None = None
        self.preview_submitted = False
        self.motion = {}
        self.reverse_start = 0
        self._page = 0
        self.reserved = 0
        layout = _layout(pose.size, self.spec.frame_count)
        if layout is None:
            return
        self.columns, width, height = layout
        if scaled_by is not None:
            # Only short, unmirrored WebP loops need a visual per cell.
            if paired or pose.video is not None or self.spec.loops is not None or self.spec.frame_count > 128:
                return
            cost = _surface_cost(*self.size) * self.spec.frame_count * 2
        else:
            cost = _surface_cost(width, height)
        with self._draw_lock:
            if paired:
                if height * 2 > _MAX_SHEET or not _can_reserve(adapter, cost, paired=True):
                    return
                self.reverse_start = self.columns * (height // self.stride)
                height *= 2
                cost *= 2
            elif not _can_reserve(adapter, cost):
                return
        if scaled_by is not None:
            # Match the live DXGI source, including how alpha is rounded
            # during scaling. Allocate each pair of buffers on first use.
            self._cells = [PTR() for _ in range(self.spec.frame_count)]
            self.surface = self._cells[0] = scaled_by._create_swapchain_for_size(*self.size, buffers=2)
        else:
            self.surface = _make(device, 9, "CreateVirtualSurface", (UINT,) * 4, width, height, _BGRA8, _PREMULTIPLIED)
        self.reserved = cost
        _reservations.add(self)

    @property
    def uses_scaled_cells(self) -> bool:
        return bool(self._cells)

    def matches(self, pose: IdlePose) -> bool:
        if self.retired or self.video is not pose.video:
            return False
        if self.motion:
            action = pose.frame.identity[1]
            entry = self.motion.get(action)
            return (entry is not None and entry[0] is pose.spec and entry[1] is pose.frame.canonical_x_flipped
                    and (not entry[1] or self.reverse_start > 0)
                    and pose.frame.identity[0] == self.key[0][0] and pose.frame.identity[2] == self.key[0][2]
                    and pose.size == self.size and pose.first == self.first)
        if self.video is None:
            hit_size = pose.size if pose.hit_image is None else pose.hit_image.size().toTuple()
            if self._mask_size != hit_size:
                return False
        return self.spec is pose.spec and self.key == pose.key

    def alternate_for(self, active: IdleAtlas) -> bool:
        """Only a complete, detached copy of this same loop can survive a decoder switch."""
        return bool(
            self.surface and not self.active and self.primer is None and self.complete
            and not self.motion and self.spec.loops is None and active.active
            and active.spec is self.spec and active.size == self.size and active.key[:2] == self.key[:2]
            and (self.video is None) != (active.video is None)
            and (self.mask is not None if self.video is not None else len(self._alpha) == self.spec.frame_count)
        )

    @property
    def complete(self) -> bool:
        return len(self.captured) == self.spec.frame_count

    def prefix(self) -> int:
        if self.complete:
            return self.spec.frame_count
        if self.spec.loops is None or self.primer is None:
            return 0
        return self.primer.written

    def can_play(self, pose: IdlePose) -> bool:
        if self.motion or self.spec.loops is None:
            return self.complete
        if pose.clock is None:
            return False
        if self.complete:
            return True
        safe = self.prefix()
        if safe >= self.spec.frame_count or self.active and self.through > pose.index:
            return True
        # A confirmed click has an exact, contiguous prefix and a relative
        # start at frame zero. Just like a running sequence it can extend
        # from the next tick without jumping to the application's old phase.
        opening = self.preview is not None and pose.clock.start_on_commit and pose.index == 0
        return safe >= pose.index + (4 if self.active or opening else 20)

    @property
    def active(self) -> bool:
        return bool(self.visual)

    def _offset(self, index: int) -> tuple[int, int]:
        row, column = divmod(index, self.columns)
        return column * self.pitch + 1, row * self.stride + 1

    def alpha_mask(self, image: QImage | None) -> QImage:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QImage

        # The strip is premultiplied. A zero-alpha pixel has all four
        # channels zero, and even alpha=1 must remain clickable.
        if (image is None or image.isNull() or image.size().toTuple() != self._mask_size
                or image.format() != QImage.Format.Format_ARGB32_Premultiplied):
            raise ValueError("Idle strip changed size or pixel format")
        if _native_alpha is not None:
            from shiboken6 import VoidPtr

            mask = QImage(*self._mask_size, QImage.Format.Format_MonoLSB)
            if not mask.isNull():
                pixels, bits = image.constBits(), mask.bits()
                check_hr(_native_alpha(
                    int(VoidPtr(pixels)), image.bytesPerLine(), int(VoidPtr(bits)), mask.bytesPerLine(), *self._mask_size,
                ), "Pack idle alpha")
        else:
            mask = image.createMaskFromColor(0, Qt.MaskMode.MaskOutColor)
        if mask.isNull():
            raise OSError("Could not retain the idle strip hit mask")
        return mask

    def capture(self, context: PTR, backbuffer: PTR, index: int, image: QImage | None = None) -> None:
        if not self.surface or index in self.captured or not 0 <= index < self.spec.frame_count:
            return
        if self.video is None:
            self._alpha[index] = self.alpha_mask(image)
        if self.write_cell(context, backbuffer, index):
            self.captured.add(index)
            self.pending += 1

    def write_cell(self, context: PTR, backbuffer: PTR, index: int) -> bool:
        """Serialize one offscreen draw with Commit and teardown on this device."""
        with self._draw_lock:
            if not self.surface or self._cells:
                return False
            self._draw(context, backbuffer, index)
            return True

    def _draw(self, context: PTR, backbuffer: PTR, index: int) -> None:
        self._copy(context, backbuffer, self.surface, self._cell_rect(index))

    def capture_scaled(self, display: DCompPresenter, index: int, image: QImage,
                       backbuffer: PTR | None = None) -> None:
        """Populate a scaled WebP cell on the UI thread, once, before publication."""
        if not 0 <= index < len(self._cells) or index in self.captured:
            return
        mask = self.alpha_mask(image)
        if backbuffer is None and self._mask_size != self.size:
            raise ValueError("Scaled cell requires the original backbuffer")
        with self._draw_lock:
            if not self._cells[index]:
                self._cells[index] = display._create_swapchain_for_size(*self.size, buffers=2)
            self._present_cell(display, self._cells[index], backbuffer, image)
        self._alpha[index] = mask
        self.captured.add(index)
        self.pending += 1

    @staticmethod
    def _present_cell(
        display: DCompPresenter, chain: PTR, backbuffer: PTR | None, image: QImage | None = None,
    ) -> None:
        if backbuffer is None:
            assert image is not None
            display._upload_to_swapchain(chain, image)
        else:
            texture = display._get_backbuffer(chain)
            try:
                com_call(display.d3d_context, 46, None, (PTR, UINT, UINT, UINT, UINT, PTR, UINT, PTR),
                         texture, 0, 0, 0, 0, backbuffer, 0, None)
            finally:
                release(texture)
        check_hr(display._dxgi(chain, 8, (UINT, UINT), 0, 0), "Present(scaled)")

    def scaled_snapshot(self, display: DCompPresenter, backbuffer: PTR) -> PTR:
        # Keep identical DXGI sampling for the first pose after a scaled loop.
        # A DComp surface rounds some translucent edge pixels differently.
        chain = display._create_swapchain_for_size(*self.size, buffers=2)
        try:
            with self._draw_lock:
                self._present_cell(display, chain, backbuffer)
            return chain
        except BaseException:
            release(chain)
            raise

    def snapshot(self, device: PTR, context: PTR, backbuffer: PTR) -> PTR:
        """Copy the successor pose so it can replace the loop in one DComp transaction."""
        surface = _make(device, 8, "CreateSurface(first frame)", (UINT,) * 4, *self.size, _BGRA8, _PREMULTIPLIED)
        try:
            with self._draw_lock:
                self._copy(context, backbuffer, surface, wintypes.RECT(0, 0, *self.size))
            return surface
        except BaseException:
            release(surface)
            raise

    def _copy(self, context: PTR, backbuffer: PTR, target: PTR, rect: wintypes.RECT) -> None:
        if _native_copy is not None:
            check_hr(_native_copy(context, backbuffer, target, C.byref(rect)), "CopyCell")
            return
        with self._destination(target, rect) as (texture, offset):
            com_call(context, 46, None, (PTR, UINT, UINT, UINT, UINT, PTR, UINT, PTR),
                     texture, 0, offset.x, offset.y, 0, backbuffer, 0, None)

    def write_strip(self, upload, image: QImage, index: int) -> bool:
        with self._draw_lock:
            if not self.surface or self._cells:
                return False
            with self._destination(self.surface, self._cell_rect(index)) as (texture, offset):
                x, y = offset.x, offset.y
                box = (UINT * 6)(x, y, 0, x + self.size[0], y + self.size[1], 1)
                upload(texture, image, C.byref(box))
            return True

    def _cell_rect(self, index: int) -> wintypes.RECT:
        x, y = self._offset(index)
        return wintypes.RECT(x, y, x + self.size[0], y + self.size[1])

    @staticmethod
    @contextmanager
    def _destination(target: PTR, rect: wintypes.RECT):
        offset = wintypes.POINT()
        surface = PTR()
        _call(target, 3, "BeginDraw", (PTR,) * 4, C.byref(rect), C.byref(_SURFACE),
              C.byref(surface), C.byref(offset))
        try:
            texture = query_interface(surface, _TEXTURE, "QueryInterface(ID3D11Texture2D)")
            try:
                # BeginDraw can return a tile of a larger allocation. Its offset
                # is independent of the requested virtual surface coordinates.
                yield texture, offset
            finally:
                release(texture)
        finally:
            release(surface)
            _call(target, 4, "EndDraw")

    def _show_cells(self, device: PTR, parent: PTR, schedule: tuple[tuple[float, int], ...],
                    period: float, begin: int, lead: float, group: int) -> None:
        # Scaling the translated sheet can round the sample coordinates
        # differently for each cell. Keep the visible image at its own origin
        # and all siblings outside the left edge of the window.
        hidden = self.size[0] + 2
        previous = schedule[0][1]
        tracks = [[(0., 0 if i == previous else hidden)] for i in range(len(self._cells))]
        for t, index in schedule[1:]:
            if previous != index:
                tracks[previous].append((t, hidden))
                tracks[index].append((t, 0))
                previous = index
        for cell, keys in zip(self._cells, tracks, strict=True):
            child = _make(device, 7, "CreateVisual(cell)")
            try:
                _call(child, 15, "SetContent(cell)", (PTR,), cell)
                clip = _animation(device, iter(keys), period, begin, lead=lead, group=group)
                try:
                    _call(child, 3, "SetOffset(cell)", (PTR,), clip)
                finally:
                    release(clip)
                _call(parent, 16, "AddVisual(cell)", (PTR, UINT, PTR), child, 0, None)
            finally:
                release(child)

    def _create_visual(self, device: PTR, clock: IdleClock | None, *, hold: int | None = None,
                       through: int | None = None, page: int = 0, rate: _RateChange | None = None,
                       group: int = 1) -> PTR:
        visual = _make(device, 7, "CreateVisual(idle)")
        try:
            if not self._cells:
                _call(visual, 15, "SetContent(idle)", (PTR,), self.surface)
            if hold is not None and self._cells:
                _call(visual, 15, "SetContent(hold)", (PTR,), self._cells[hold])
                return visual
            if hold is not None:
                for slot, value in zip((4, 6), self._offset(page + hold), strict=True):
                    _call(visual, slot, "SetOffset(hold)", (C.c_float,), -value)
                return visual
            assert clock is not None
            stretch = clock.stretch
            period = self.spec.cycle_ms * stretch / 1000
            repeat = self.spec.loops is None
            lead = 0.0
            if rate is not None:
                lead = (rate.boundaries[-1] - rate.boundaries[0]) / 1e9
                begin = IdleClock(0, 1, 0, rate.boundaries[0]).begin_ticks(period, repeat=False)
                schedule = tuple(rate.steps(self.spec, clock))
            else:
                if not repeat and clock.start_on_commit:
                    # Start with cell zero on the first composition pass, even if
                    # the compositor takes several display intervals to catch up.
                    begin = None
                else:
                    begin = clock.begin_ticks(period) if repeat else clock.begin_ticks(period, repeat=False)
                starts = tuple(accumulate(self.spec.durations[:through], initial=0))
                if not repeat:
                    period = starts[-1] * stretch / 1000
                schedule = tuple((t * stretch / 1000, i) for i, t in enumerate(starts[:-1]))
            if self._cells:
                assert begin is not None and repeat
                self._show_cells(device, visual, schedule, period, begin, lead, group)
                return visual
            for axis, slot in enumerate((3, 5)):
                steps = ((t, self._offset(page + i)[axis]) for t, i in schedule)
                animation = _animation(device, steps, period, begin, repeat=repeat, lead=lead, group=group)
                try:
                    _call(visual, slot, "SetOffset(idle)", (PTR,), animation)
                finally:
                    release(animation)
            return visual
        except BaseException:
            release(visual)
            raise

    def play(self, device: PTR, parent: PTR, swapchain: PTR, pose: IdlePose,
             replacing: IdleAtlas | None = None) -> None:
        clock = pose.clock
        page = self.reverse_start if pose.frame.canonical_x_flipped else 0
        turn = self._page != page
        if clock is None:
            if turn or not self.active or self._held != pose.index:
                visual = self._create_visual(device, None, hold=pose.index, page=page)
                self._install(device, parent, swapchain, visual, replacing)
                self._page = page
            self.clock, self.mask, self._held = None, pose.mask, pose.index
            return
        limit = max(self.through, self.prefix())
        if self.spec.loops is not None and self.primer is not None and not self.primer.is_alive():
            # Retain the last safe boundary even if the optional decoder stopped early.
            self.primer.publish(self)
            self.primer = None
        extend = (self.spec.loops is not None and self.through < limit and
                  (limit == self.spec.frame_count or pose.index + 12 >= self.through))
        if (not turn and not extend and self.clock and self.clock.start_on_commit and not clock.start_on_commit
                and self.clock.stretch == clock.stretch and 0 < pose.index < self.through):
            # The first regular tick carries the confirmed application epoch.
            # Keep the compositor's running prefix until it needs extending.
            self.clock, self.mask = clock, pose.mask
            return
        if (not turn and not extend and self.clock and clock.origin_ms == self.clock.origin_ms and clock.stretch == self.clock.stretch
                and (not self._refresh_ns or perf_counter_ns() < self._refresh_ns)):
            self.mask = pose.mask
            return
        rate = None
        if (self.clock is not None and clock.stretch != self.clock.stretch
                and self.spec.loops is None and not self.motion and not turn):
            rate = _change_rate(self.spec, self._rate, self.clock, clock,
                                switching=bool(self.retired and self.decoder_until))
        elif (replacing is not None and replacing.retired and replacing.clock is clock
              and replacing.spec is self.spec and replacing.key[:2] == self.key[:2]
              and replacing._rate is not None and perf_counter_ns() < replacing._rate.boundaries[-1]):
            # The source changed mid-transition. Continue the visual and
            # the hit test on exactly the same remaining cell boundaries.
            rate = replacing._rate
        period = self.spec.cycle_ms * clock.stretch / 1000
        group = 1
        if self.spec.loops is None and not self.motion and rate is None:
            group = _repeat_group(period, self.spec.frame_count)
        visual = self._create_visual(device, clock, through=limit, page=page, rate=rate, group=group)
        self._install(device, parent, swapchain, visual, replacing)
        if clock.start_on_commit and device:
            estimated = _estimated_start_ns(device)
            if estimated is not None:
                clock = replace(clock, sampled_ns=estimated)
        self._rate = rate
        self._page = page
        self.through = limit
        self.clock, self.mask, self._held = clock, pose.mask, None
        # On Windows the repeat interval can round to multiples of 1/1024 s.
        # A 3067 ms loop then drifts by ~7.5 ms/minute. Renew both tracks
        # together against the original epoch while the previous visual runs.
        # No image is uploaded again, and exact intervals need no renewal.
        # A few cycles on a single track can lower the observed error.
        # Keep renewing against the source epoch in either case.
        period *= group
        repeats = 4 if group > 1 else 2
        self._refresh_ns = (
            0 if self.spec.loops is not None or (period * 1024).is_integer() else perf_counter_ns() + round(period * repeats * 1e9)
        )
        if rate is not None and self._refresh_ns:
            self._refresh_ns = max(self._refresh_ns, rate.boundaries[-1])
        self.pending = 0

    def _install(self, device: PTR, parent: PTR, swapchain: PTR, visual: PTR,
                 replacing: IdleAtlas | None = None) -> None:
        old = self if replacing is None else replacing
        removed = added = False
        try:
            if old.visual:
                _call(parent, 17, "RemoveVisual(idle)", (PTR,), old.visual)
                removed = True
            else:
                _call(parent, 15, "SetContent(clear)", (PTR,), None)
            _call(parent, 16, "AddVisual(idle)", (PTR, UINT, PTR), visual, 0, None)
            added = True
            with self._draw_lock:
                _call(device, 3, "Commit(idle)")
        except BaseException:
            try:
                if added:
                    _call(parent, 17, "RemoveVisual(cancel)", (PTR,), visual)
                if removed:
                    _call(parent, 16, "AddVisual(restore)", (PTR, UINT, PTR), old.visual, 0, None)
                elif not old.visual:
                    _call(parent, 15, "SetContent(restore)", (PTR,), swapchain)
                with self._draw_lock:
                    _call(device, 3, "Commit(restore)")
            finally:
                release(visual)
            raise
        old.forget_visual()
        self.visual = visual
        if self.preview is not None:
            self.preview.set()
            self.preview = None
            self._release_preview_return()

    def _index(self, clock: IdleClock) -> int:
        now = perf_counter_ns()
        if self._rate is not None and now < self._rate.boundaries[-1]:
            return self._rate.ordinal(now) % self.spec.frame_count
        elapsed = (now - clock.start_ns) / 1_000_000
        source = int(elapsed / clock.stretch)
        if self.spec.loops is not None:
            source = min(self.spec.cycle_ms - 1, source)
        ix = self.spec.frame_index_at(source)
        return min(ix, self.through - 1) if self.spec.loops is not None and self.through else ix

    def index_now(self) -> int:
        """Sample the compositor phase without seeking the suspended reader."""
        return self._index(self.clock) if self.clock is not None else self._held or 0

    def hit_cell(self, mask: CompactHitmask, index: int) -> int:
        if mask is self.mask:
            if self._held is not None:
                return self.first + self._held
            if self.clock is not None:
                return self.first + self._index(self.clock)
        return index

    def strip_mask(self, frame: RenderedFrame) -> QImage | None:
        if not self._alpha or frame.identity[:3] != self.key[0]:
            return None
        if self._held is not None:
            return self._alpha.get(self._held)
        return self._alpha.get(self._index(self.clock)) if self.clock is not None else None

    def retire(self, device: PTR, parent: PTR, swapchain: PTR) -> None:
        """Freeze a suspended pack until its replacement can actually be drawn."""
        self.retired = True
        if self.clock is not None:
            index = self._index(self.clock)
            visual = self._create_visual(device, self.clock, hold=index, page=self._page)
            self._install(device, parent, swapchain, visual)
            self.clock, self._held = None, index

    def detach(self, parent: PTR, replacement: PTR) -> None:
        """Include this in the commit that exposes the next successful draw."""
        _call(parent, 15, "SetContent(next)", (PTR,), replacement)
        _call(parent, 17, "RemoveVisual(idle)", (PTR,), self.visual)
        self.forget_visual()

    def forget_visual(self) -> None:
        release(self.visual)
        # The immutable input mask belongs to the cached cells, including
        # when a different action temporarily owns the window.
        self.clock = self._held = self._rate = None

    def _release_preview_return(self) -> None:
        if self.preview_return is not None:
            self.preview_return.close()
            self.preview_return = None

    def close(self) -> None:
        self._release_preview_return()
        if self.primer is not None:
            self.primer.cancel()
            self.primer = None
        self.forget_visual()
        self.mask = None
        self._alpha.clear()
        with self._draw_lock:
            # For per-frame swapchains, surface aliases the first item.
            for cell in self._cells[1:]:
                release(cell)
            self._cells.clear()
            release(self.surface)
        _reservations.discard(self)
        self.reserved = 0
