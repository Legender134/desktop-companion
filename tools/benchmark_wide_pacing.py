"""Measure wide-action playback with the production Qt window and strip pipeline."""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from functools import wraps
import hashlib
import json
import logging
import math
import os
from pathlib import Path
from random import Random
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Condition, Event, Lock, Thread, get_ident
from time import perf_counter_ns
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PySide6.QtCore import QEventLoop, QObject, QRect, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter
from PySide6.QtWidgets import QApplication

from shiyi_desktop_pet import _qt_image_workers
from shiyi_desktop_pet._pet_manifest import _load_manifest
from shiyi_desktop_pet.addon_pack import apply_addon_pack, read_addon_metadata
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.pet_registry import PetRegistrySnapshot
from shiyi_desktop_pet.pet_window import PetWindow
from shiyi_desktop_pet.settings import AppSettings, SettingsStore


_DPIS = (100, 175, 200)
_DRAIN_CYCLES = 20
_OPENING_ROWS = 4
_MIB = 1024 * 1024
_ACTIONS = {
    "reincarnationLight": 960,
    "shatteredMoonDomain": 850,
    "ringInferno": 886,
    "cultivationLotus": 790,
    "ringTwinPhoenix": 928,
    "luoyunRainFirefly": 810,
}
_DRAIN_FIELDS = ("decode_bytes", "inflight_reads", "composition_leases", "active_strip_rows",
                 "queued_strip_rows", "planned_surface_bytes")


class Inconclusive(RuntimeError):
    """Required fixture or observation is unavailable."""


class MeasurementFailed(RuntimeError):
    """The production workload failed while a gate was being measured."""


def _emit(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=True, sort_keys=True), flush=True)


def _ms(nanoseconds):
    return nanoseconds / 1_000_000


def _nearest_rank(values, percentile):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * percentile) - 1)] if ordered else None


def _wait_until(predicate, timeout_ms, *, interval_ms=10):
    """Wait through the Qt event dispatcher so the production timers keep running."""
    deadline = perf_counter_ns() + timeout_ms * 1_000_000
    if predicate():
        return True
    loop = QEventLoop()
    timer = QTimer()
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    timer.setInterval(interval_ms)
    errors = []
    matched = False

    def poll():
        nonlocal matched
        try:
            if perf_counter_ns() < deadline:
                matched = bool(predicate())
                if not matched:
                    return
        except BaseException as error:
            errors.append(error)
        loop.quit()

    timer.timeout.connect(poll)
    try:
        timer.start()
        while perf_counter_ns() < deadline:
            matched = False
            loop.exec()
            if errors:
                raise errors[0]
            if not matched:
                break  # Timed out or the outer application requested an exit.
            # Another queued presentation can replace the observed frame
            # before exec() unwinds. Keep the original deadline in that case.
            if predicate():
                return True
        return False
    finally:
        # Diagnostics can retain the Python frame beyond the end of the wait.
        # Never leave the old poll running against a retired window or decoder.
        timer.stop()
        timer.timeout.disconnect(poll)


def _synthetic_base(root, metadata):
    """Create only the missing base poses; measured WebP strips come from the add-on."""
    directory = root / metadata["petId"]
    directory.mkdir()
    width, height = 768, 992
    forms = {}
    actions = {}
    atlases = {}
    for index, form in enumerate(metadata["formAdditions"]):
        atlas = f"benchmarkAtlas{index}"
        filename = f"benchmark_idle_{index}.webp"
        image = QImage(width * 6, height, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        for column in range(6):
            painter.fillRect(column * width + 20 + column, 0, width - 40 - column, height,
                             QColor(50 + index * 24, 140 + column * 11, 185))
        painter.end()
        if not image.save(str(directory / filename), "WEBP", 90):
            raise Inconclusive("Qt WebP encoder unavailable for synthetic base")
        atlases[atlas] = {"path": filename, "rowStrips": [filename],
                         "cellWidth": width, "cellHeight": height}
        layer = {"atlas": atlas, "row": 0, "startColumn": 0,
                 "anchorX": width // 2, "anchorY": height, "hitTest": True}
        idle = f"benchmarkIdle{index}"
        interaction = f"benchmarkEmote{index}"
        actions[idle] = {"label": "Synthetic idle", "role": "idle", "frameCount": 6, "frameMs": 50,
                         "loop": True, "layers": [layer]}
        actions[interaction] = {"label": "Synthetic interaction", "role": "interaction",
                                "frameCount": 1, "frameMs": 50, "layers": [layer]}
        forms[form] = {"label": form, "idleAction": idle, "representativeAction": idle,
                       "interactionActions": [interaction]}

    default = "default"
    layer = actions[forms[default]["idleAction"]]["layers"][0]
    for direction in ("Right", "Left"):
        key = f"benchmarkMove{direction}"
        forms[default][f"move{direction}Action"] = key
        actions[key] = {"label": direction, "role": "move", "direction": direction.lower(),
                        "frameCount": 1, "frameMs": 50, "loop": True, "layers": [layer]}
    transformations = {}
    other_forms = [form for form in forms if form != default]
    for index, key in enumerate(metadata.get("transformationAdditions", {})):
        target = next((form for form in other_forms if key.lower() == f"to{form}".lower()), None)
        if target is None:
            raise Inconclusive(f"Unrecognized fixture transformation {key}")
        enter, leave = f"benchmarkEnter{index}", f"benchmarkExit{index}"
        for action in (enter, leave):
            actions[action] = {"label": action, "role": "interaction", "frameCount": 1,
                               "frameMs": 50, "layers": [layer]}
        transformations[key] = {"label": key, "fromForm": default, "toForm": target,
                                "enterAction": enter, "exitAction": leave,
                                "residentActions": [{"action": enter, "weight": 1}],
                                "minDurationMs": 900_000, "maxDurationMs": 1_200_000,
                                "showInMenu": False}
    path = directory / "pet.json"
    path.write_text(json.dumps({
        "id": metadata["petId"], "displayName": "Benchmark synthetic base",
        "description": "UHD idle footprint and form fixtures",
        "spriteVersionNumber": 4, "pixelRatio": 2.0, "defaultForm": default,
        "atlases": atlases, "actions": actions, "forms": forms, "transformations": transformations,
    }), encoding="utf-8")
    return path


def _load_fixture(base, addon, scratch):
    metadata = read_addon_metadata(addon)
    if metadata.get("category") != "wide-spells" or set(metadata.get("actions", {})) != set(_ACTIONS):
        raise Inconclusive("The fixture must contain all six installed wide-spells actions")
    if base is None:
        base = _synthetic_base(scratch, metadata)
    manifest = base / "pet.json" if base.is_dir() else base
    definition = _load_manifest(json.loads(manifest.read_text(encoding="utf-8-sig")), manifest,
                                is_bundled=False)
    definition = apply_addon_pack(definition, addon)
    for action in definition.actions:
        if action.key not in _ACTIONS:
            continue
        if (action.spec.frame_count != _ACTIONS[action.key] or action.spec.loops != 1
                or action.spec.hold_ms or action.spec.cycle_ms != round(action.spec.frame_count * 1000 / 60)):
            raise Inconclusive(f"{action.key} does not match the expected authored 60-fps clip")
        if action.audio_path is None or not action.audio_path.is_file():
            raise Inconclusive(f"{action.key} WAV is unavailable")
        if len(action.layers) != 1:
            raise Inconclusive(f"{action.key} is not a single-layer wide clip")
        atlas = next(atlas for atlas in definition.atlases if atlas.key == action.layers[0].atlas_id)
        if (atlas.cell_width, atlas.cell_height) != (2560, 1440) or not atlas.row_strips:
            raise Inconclusive(f"{action.key} UHD strips are unavailable")
    # The manifest alone has no installation tier. Match the metadata set
    # by PetRegistry for the UHD base required by the wide-spells add-on.
    return replace(definition, is_hd_pack=True, pack_tier="uhd")


class _Registry:
    """Expose exactly the read-only base and add-on selected by the caller."""

    def __init__(self, definition):
        self.snapshot = PetRegistrySnapshot((definition,), ())

    def refresh(self):
        return self.snapshot

    def publish_snapshot(self, snapshot):
        self.snapshot = snapshot


class _Hook(QObject):
    digit_intent_pressed = Signal(object)
    hook_failed = Signal(str)

    def __init__(self, *args, **kwargs):
        super().__init__()

    def set_input_snapshot(self, snapshot):
        self.snapshot = snapshot

    def set_enabled(self, enabled):
        self.enabled = enabled

    def stop(self):
        pass


class _UIOnlyTray:
    def __init__(self, *args):
        pass

    def set_companion_icon(self, *args):
        pass

    def hide(self):
        pass

    def show_message(self, title, message):
        logging.getLogger(__name__).warning("%s — %s", title, message)


class _DisabledStartup:
    def is_enabled(self):
        return False


@dataclass(frozen=True)
class _Pose:
    index: int
    exact: bool
    time_ns: int


@dataclass
class _Trial:
    action: str
    expected_poses: int
    duration_ms: int
    triggered_ns: int = 0
    start_ns: int = 0
    end_ns: int = 0
    target: int | None = None
    selector_ns: list[int] = field(default_factory=list)
    submitted: list[_Pose] = field(default_factory=list)
    video_submissions: int = 0
    ready_ns: dict[int, int] = field(default_factory=dict)
    commit_ns: dict[int, int] = field(default_factory=dict)
    paint_ns: list[int] = field(default_factory=list)
    wake: Callable[[], None] | None = None
    audio_request_ns: int = 0
    audio_playing_ns: int = 0

    def submit(self, index, exact, time_ns, *, video=False):
        if not self.submitted or self.submitted[-1].index != index:
            self.submitted.append(_Pose(index, exact, time_ns))
            self.video_submissions += int(video)
            if self.wake is not None:
                self.wake()

    def wait(self, predicate, timeout_ms):
        if predicate():
            return True
        loop = QEventLoop()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)

        def wake():
            if predicate():
                loop.quit()

        self.wake = wake
        try:
            timer.start(timeout_ms)
            loop.exec()
        finally:
            self.wake = None
        return bool(predicate())

    def metrics(self, poses):
        first = poses[0] if poses else None
        authored_end = self.start_ns + self.duration_ms * 1_000_000
        timestamps = [pose.time_ns for pose in poses]
        if timestamps:
            timestamps.append(max(authored_end, self.end_ns, timestamps[-1]))
        holds = [_ms(right - left) for left, right in zip(timestamps, timestamps[1:])]
        exact = len({pose.index for pose in poses if pose.exact})
        pick_times = tuple(self.ready_ns.values())
        intervals = [_ms(right - left) for left, right in zip(pick_times, pick_times[1:])]
        commit_to_paint = [_ms(pose.time_ns - self.commit_ns[pose.index]) for pose in self.submitted
                           if pose.index in self.commit_ns]
        return {
            "expected_poses": self.expected_poses,
            "exact_poses": exact,
            "fallback_poses": sum(not pose.exact for pose in poses),
            "presented_poses": len(poses),
            "submitted_poses": len(self.submitted),
            "video_submissions": self.video_submissions,
            "monotonic": all(left.index < right.index for left, right in zip(poses, poses[1:])),
            "first_frame": first.index if first is not None else None,
            "exact_fraction": exact / self.expected_poses,
            "opening_ms": _ms(first.time_ns - self.triggered_ns) if first is not None else None,
            "hold_p95_ms": _nearest_rank(holds, 0.95),
            "hold_p99_ms": _nearest_rank(holds, 0.99),
            "hold_max_ms": max(holds, default=None),
            "selector_p99_ms": _nearest_rank([_ms(ns) for ns in self.selector_ns], 0.99),
            "selector_samples": len(self.selector_ns),
            "selector_delivery_p95_ms": _nearest_rank(intervals, 0.95),
            "paint_p95_ms": _nearest_rank([_ms(ns) for ns in self.paint_ns], 0.95),
            "commit_to_paint_p95_ms": _nearest_rank(commit_to_paint, 0.95),
            "audio_request_relative_ms": (
                _ms(self.audio_request_ns - first.time_ns) if first and self.audio_request_ns else None
            ),
            "qt_audio_playing_relative_ms": (
                _ms(self.audio_playing_ns - first.time_ns) if first and self.audio_playing_ns else None
            ),
        }


class _ObservedWindow(PetWindow):
    def __init__(self, catalog, *, sampler, backend):
        self.trial = None
        self.sampler = sampler
        self._exact = False
        super().__init__(catalog, use_window_mask=False, enable_dcomp=backend == "dcomp")

    def set_frame(self, frame, *args, **kwargs):
        identity = frame.identity
        trial = self.trial
        if trial is not None and _pose_index(identity, trial.action) is not None:
            self._exact = identity[3] == (0 if trial.target is None else trial.target)
        super().set_frame(frame, *args, **kwargs)

    def _observed_pose(self):
        if self.trial is None or self.current_frame is None:
            return None
        return _pose_index(self.current_frame.identity, self.trial.action)

    def _present_current_frame(self, *, dcomp_checked=False):
        index = self._observed_pose()
        if index is not None:
            self.trial.commit_ns.setdefault(index, perf_counter_ns())
        super()._present_current_frame(dcomp_checked=dcomp_checked)
        if (index is not None and self.hardware_accelerated and self.frame_presented
                and index == self._observed_pose()):
            self.trial.submit(index, self._exact, perf_counter_ns(), video=self.video_hw_active)

    def paintEvent(self, event):
        before = perf_counter_ns()
        super().paintEvent(event)
        index = self._observed_pose()
        if index is None or self.hardware_accelerated:
            return
        if self.sampler is not None:
            color = self.sampler.mark(self, index, self._exact)
            painter = QPainter(self)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            painter.fillRect(_marker_rect(self.width(), self.height()), color)
            painter.end()
        now = perf_counter_ns()
        self.trial.paint_ns.append(now - before)
        self.trial.submit(index, self._exact, now)


def _pose_index(identity, action):
    if isinstance(identity, tuple) and len(identity) == 5 and identity[1] == action:
        return identity[3]
    return None


def _marker_rect(width, height):
    return QRect(width // 2 - 6, height * 3 // 4 - 6, 12, 12)


class _NativeSampler:
    """Correlate changing diagnostic pixels observed on the Windows desktop."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._win = wintypes
        self._user = ctypes.WinDLL("user32")
        self._gdi = ctypes.WinDLL("gdi32")
        self._user.GetForegroundWindow.argtypes = ()
        self._user.GetForegroundWindow.restype = wintypes.HWND
        self._user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self._user.GetWindowThreadProcessId.restype = wintypes.DWORD
        self._user.GetDC.argtypes = [wintypes.HWND]
        self._user.GetDC.restype = wintypes.HDC
        self._user.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        self._user.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        self._user.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        self._gdi.GetPixel.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        self._gdi.GetPixel.restype = wintypes.DWORD
        self._lock = Lock()
        self._stop = Event()
        self._color_id = 0
        self._position = None
        self._trial = None
        self._markers = {}
        self._last_marker = None
        self._visible = []
        self.samples = 0
        self._thread = Thread(target=self._sample, name="WideBenchmarkDesktopPixels", daemon=True)
        self._thread.start()

    def visible_unfocused(self, window):
        """Check GUI state on the Qt thread, independently of the pixel reader."""
        pid = self._win.DWORD()
        foreground = self._user.GetForegroundWindow()
        return bool(foreground and self._user.GetWindowThreadProcessId(foreground, self._ctypes.byref(pid))
                    and pid.value != os.getpid() and window.isVisible() and not window.isMinimized()
                    and window.windowHandle().isExposed()
                    and window.frameGeometry().intersects(window.screen().geometry()))

    def reset(self, trial):
        with self._lock:
            self._trial = trial
            self._position = None
            self._markers.clear()
            self._last_marker = None
            self._visible.clear()

    def mark(self, window, index, exact):
        # Reuse a marker for repaint of the same authored pose. Color sequences
        # remain unique across trials so a delayed compositor frame cannot alias.
        with self._lock:
            identity = window.trial, index, exact
            if self._last_marker is not None and self._last_marker[0] == identity:
                return self._last_marker[1]
            self._color_id += 1
            encoded = (self._color_id * 0x10671 + 0x2141FF) & 0xFFFFFF
            color = QColor(encoded & 255, (encoded >> 8) & 255, (encoded >> 16) & 255)
            hwnd = int(window.winId())
            rect = self._win.RECT()
            if self._user.GetClientRect(hwnd, self._ctypes.byref(rect)):
                point = self._win.POINT(rect.right // 2, rect.bottom * 3 // 4)
                if self._user.ClientToScreen(hwnd, self._ctypes.byref(point)):
                    self._position = (point.x, point.y)
            self._markers[encoded] = index, exact
            self._last_marker = identity, color
            return color

    def _sample(self):
        context = self._user.GetDC(None)
        if not context:
            return
        previous = None
        try:
            while not self._stop.is_set():
                with self._lock:
                    position, trial = self._position, self._trial
                if position is not None:
                    color = self._gdi.GetPixel(context, *position)
                    when = perf_counter_ns()
                    with self._lock:
                        if trial is self._trial:
                            self.samples += color != 0xFFFFFFFF
                            identity = self._markers.get(color)
                            if identity is not None and previous != (id(trial), color):
                                previous = id(trial), color
                                self._visible.append(_Pose(*identity, when))
                self._stop.wait(0.001)
        finally:
            self._user.ReleaseDC(None, context)

    def observations(self):
        with self._lock:
            return list(self._visible)

    def close(self):
        self._stop.set()
        self._thread.join(timeout=2.0)


@contextmanager
def _dcomp_marker(window_supplier):
    """Put the marker in the same native backbuffer before its Present call."""
    from shiyi_desktop_pet import _dcomp_presenter as dcomp, _video_shader
    import ctypes
    from ctypes import wintypes

    class Box(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint) for name in ("left", "top", "front", "right", "bottom", "back")]

    original = dcomp._com_call
    render = _video_shader._VideoShader.render
    ptr, uint = ctypes.c_void_p, wintypes.UINT

    def mark(pointer, backbuffer, size):
        window = window_supplier()
        presenter = window._dcomp if window is not None else None
        if presenter is None or pointer is not presenter._ctx or window._observed_pose() is None:
            return
        color = window.sampler.mark(window, window._observed_pose(), window._exact)
        rect = _marker_rect(*size)
        pixels = (ctypes.c_uint32 * (rect.width() * rect.height()))(
            *([color.rgba()] * (rect.width() * rect.height()))
        )
        box = Box(rect.left(), rect.top(), 0, rect.right() + 1, rect.bottom() + 1, 1)
        original(pointer, 48, None, (ptr, uint, ptr, ptr, uint, uint),
                 backbuffer, 0, ctypes.byref(box), ctypes.cast(pixels, ptr), rect.width() * 4, 0)

    def com_call(pointer, method_index, result_type, argument_types, *args):
        result = original(pointer, method_index, result_type, argument_types, *args)
        # CPU surface upload. A constant buffer update also uses slot 48,
        # but has no row pitch and must never receive pixels.
        if method_index == 48 and len(args) == 6 and args[4]:
            window = window_supplier()
            if window is not None:
                mark(pointer, args[0], window._scaled_image.size().toTuple())
        return result

    def render_marked(shader, source, subresource, backbuffer, content_size, output_size, **kwargs):
        render(shader, source, subresource, backbuffer, content_size, output_size, **kwargs)
        # A hardware video pose has no CPU image. Mark the completed draw
        # while the same D3D context and backbuffer are still acquired.
        mark(shader._context, backbuffer, output_size)

    with patch.object(dcomp, "_com_call", com_call), patch.object(_video_shader._VideoShader, "render", render_marked):
        yield


@contextmanager
def _observe_guards(wide_atlases):
    """Count cold WebP reads on either path, blocking waits, and wide raw cache puts."""
    from shiyi_desktop_pet import _animation_atlas
    from shiyi_desktop_pet.async_preloader import SurfaceCache

    owner = get_ident()
    counters = Counter()
    conditions = set()
    read_image, wait_future, wait_condition, put = QImageReader.read, Future.result, Condition.wait, SurfaceCache.put

    def read(reader, *args):
        if get_ident() == owner and bytes(reader.format()).lower() == b"webp":
            counters["gui_cold_decodes"] += 1
        return read_image(reader, *args)

    # Older revisions use QImageReader exclusively. Keep the same instrument
    # usable there so before/after measurements enforce identical GUI gates.
    decoder = getattr(_animation_atlas, "_webp_decoder", None)
    native_guard = nullcontext()
    if decoder is not None:
        read_strip = decoder.read_strip

        def native(*args, **kwargs):
            if get_ident() == owner:
                counters["gui_cold_decodes"] += 1
            return read_strip(*args, **kwargs)

        native_guard = patch.object(decoder, "read_strip", native)

    def result(future, *args, **kwargs):
        if get_ident() == owner and not future.done():
            counters["gui_future_waits"] += 1
        return wait_future(future, *args, **kwargs)

    def wait(condition, *args, **kwargs):
        if get_ident() == owner and condition in conditions:
            counters["gui_budget_waits"] += 1
        return wait_condition(condition, *args, **kwargs)

    def cache_put(cache, identity, *args, **kwargs):
        stored = put(cache, identity, *args, **kwargs)
        if isinstance(identity, tuple) and len(identity) == 2 and isinstance(identity[1], tuple):
            raw = identity[1]
            if len(raw) == 2 and raw[0] == "raw":
                atlas = raw[1][0] if isinstance(raw[1], tuple) else raw[1]
                if stored and atlas in wide_atlases:
                    counters["wide_raw_insertions"] += 1
        return stored

    with native_guard, patch.multiple(QImageReader, read=read), patch.multiple(Future, result=result), \
            patch.multiple(Condition, wait=wait), patch.multiple(SurfaceCache, put=cache_put):
        yield counters, conditions


def _playback_gates(metrics):
    bounds = {"hold_p95_ms": 20, "hold_p99_ms": 33.4, "hold_max_ms": 50}
    failures = [measurement for measurement, limit in bounds.items()
                if metrics[measurement] is None or metrics[measurement] > limit]
    if metrics["exact_poses"] < math.ceil(metrics["expected_poses"] * 0.99):
        failures.append("exact_poses")
    if metrics["first_frame"] != 0:
        failures.append("exact_opening_frame")
    if not metrics["monotonic"]:
        failures.append("monotonic_poses")
    if metrics["opening_ms"] is None or metrics["opening_ms"] > 700:
        failures.append("cold_opening_max")
    if metrics["selector_p99_ms"] is None or metrics["selector_p99_ms"] >= 2:
        failures.append("selector_p99_ms")
    return failures


def _opening_poses(pet, action):
    quality = pet._effects_quality()
    catalog = pet.catalog
    rows = list(catalog._row_frame_map(action, quality))[:_OPENING_ROWS]
    if len(rows) != _OPENING_ROWS:
        raise Inconclusive(f"{action} does not have four opening strip rows")
    identities = tuple(key for atlas, row in rows
                       for key in catalog.row_frame_identities(action, atlas, row, quality, canonical=True))
    if len(identities) != 24:
        raise Inconclusive(f"{action} does not have 24 authored opening poses")
    return identities


def _native_cap(pet, action):
    # Older revisions had a backend-only cap. Keep before/after runs on the
    # same harness, always querying the target action on newer revisions.
    return pet._cap_to_native(action) if hasattr(pet.catalog, "caps_strip_surface") else pet._cap_to_native()


def _opening_ready(pet, action, identities, *, all_poses):
    scale, dpr, cap = pet.scale_percent, pet.window.devicePixelRatioF(), _native_cap(pet, action)
    if all_poses:
        return pet._preloader.are_frames_cached(identities, scale, dpr, cap_to_native=cap)
    return any(pet._preloader.is_frame_cached(key, scale, dpr, cap_to_native=cap) for key in identities)


def _displaying_idle(pet):
    frame = pet.window.current_frame
    action = pet.catalog.idle_action_for(pet.stable_form_id)
    return (frame is not None and isinstance(frame.identity, tuple)
            and action in frame.identity and pet.timeline.action == action
            and pet._pending_transaction is None)


def _return_to_idle(pet):
    if not _displaying_idle(pet):
        pet.trigger_action(pet.catalog.idle_action_for(pet.stable_form_id))
    if not _wait_until(lambda: _displaying_idle(pet), 5_000):
        raise MeasurementFailed("Could not stabilize the idle surface between measurements")


def _watch_playback(pet, trial, sampler):
    @contextmanager
    def observe():
        show, start, play = pet._show_action_frame, pet.timeline.start, pet._audio_player.play
        get_wav = pet._audio_player._get_or_create_wav_effect
        watched_effects = set()

        @wraps(show)
        def select(action, index, *args, **kwargs):
            if action != trial.action:
                return show(action, index, *args, **kwargs)
            previous = trial.target
            trial.target = index
            try:
                before = perf_counter_ns()
                exact = show(action, index, *args, **kwargs)
                elapsed = perf_counter_ns() - before
                if exact and not kwargs.get("synchronous") and trial.start_ns and index > 0:
                    trial.selector_ns.append(elapsed)
                    trial.ready_ns.setdefault(index, before + elapsed)
                return exact
            finally:
                trial.target = previous

        @wraps(start)
        def timeline_start(action, *args, **kwargs):
            if action == trial.action and not trial.start_ns:
                trial.start_ns = perf_counter_ns()
            elif action != trial.action and trial.start_ns and not trial.end_ns:
                trial.end_ns = perf_counter_ns()
            result = start(action, *args, **kwargs)
            if trial.wake is not None:
                trial.wake()
            return result

        @wraps(play)
        def audio_play(path, *args, **kwargs):
            if path == pet.catalog.definition(trial.action).audio_path:
                trial.audio_request_ns = perf_counter_ns()
            return play(path, *args, **kwargs)

        @wraps(get_wav)
        def watch_wav(path):
            effect = get_wav(path)
            if (effect is not None and effect not in watched_effects
                    and path == pet.catalog.definition(trial.action).audio_path):
                def playing():
                    if effect.isPlaying() and not trial.audio_playing_ns:
                        trial.audio_playing_ns = perf_counter_ns()
                effect.playingChanged.connect(playing)
                watched_effects.add(effect)
                connections.append((effect, playing))
            return effect

        pet.window.trial = trial
        if sampler is not None:
            sampler.reset(trial)
        connections = []
        try:
            with patch.object(pet, "_show_action_frame", select), patch.object(pet.timeline, "start", timeline_start), \
                    patch.object(pet._audio_player, "play", audio_play), \
                    patch.object(pet._audio_player, "_get_or_create_wav_effect", watch_wav):
                yield
        finally:
            pet.window.trial = None
            for effect, callback in connections:
                effect.playingChanged.disconnect(callback)
            if sampler is not None:
                sampler.reset(None)

    return observe()


@contextmanager
def _observe_exposure(sampler, windows):
    if sampler is None:
        yield
        return
    lost = False

    def check():
        nonlocal lost
        lost |= not all(sampler.visible_unfocused(window) for window in windows)

    check()
    if lost:
        raise Inconclusive("Window must be exposed, unfocused and on the desktop")
    monitor = QTimer()
    monitor.timeout.connect(check)
    monitor.start(125)
    try:
        yield
    finally:
        monitor.stop()
    check()
    if lost:
        raise Inconclusive("Window lost exposure or gained focus during playback")


def _run_trial(pet, action, sampler, *, opening_only):
    spec = pet.catalog.spec(action)
    trial = _Trial(action, spec.frame_count, spec.cycle_ms)
    with _observe_exposure(sampler, (pet.window,)), _watch_playback(pet, trial, sampler):
        trial.triggered_ns = perf_counter_ns()
        pet.trigger_action(action)
        opened = trial.wait(lambda: bool(trial.start_ns and trial.submitted), 5_000)
        finished = opening_only
        if opened and not opening_only:
            finished = trial.wait(lambda: bool(trial.end_ns), spec.cycle_ms + 3_000)
        if sampler is None:
            poses = trial.submitted
        else:
            _wait_until(lambda: bool(sampler.observations()), 250)
            poses = sampler.observations()
            if trial.submitted and len(poses) < min(10, len(trial.submitted)):
                raise Inconclusive("Desktop compositor markers could not be observed; check occlusion and display access")
        metrics = trial.metrics(poses)
        metrics["finished"] = opened and finished
    return metrics


def _saturate(pet, resources, action):
    """Feed consecutive production jobs without media-clock pacing or cell expiry."""
    catalog = pet.catalog
    quality, scale, dpr = pet._effects_quality(), pet.scale_percent, pet.window.devicePixelRatioF()
    cap = _native_cap(pet, action)
    # Sample a contiguous part of each spell so the traffic reflects its codec
    # complexity. The complete spell is measured separately with the real timer.
    plans = list(catalog._row_frame_map(action, quality).items())
    sample = plans[len(plans) // 3:len(plans) // 3 + 24]
    if len(sample) != 24 or any(len(entries) != 6 for _, entries in sample):
        raise Inconclusive(f"{action} lacks 24 full producer sample rows")
    row_bytes = catalog.strip_surface_bytes(action, scale, dpr, quality, cap_to_native=cap)
    if not row_bytes:
        raise Inconclusive(f"{action} does not have production strip surfaces")
    pet.window.hide()
    pet._set_strip_context(action, None)
    if not _wait_until(lambda: _drained(resources.metrics()), 5_000):
        raise MeasurementFailed("The previous workload did not drain before saturation")
    pet._preloader.surface_cache.clear()
    decoder = catalog.decode_strip_batch
    published = set()
    lock = Lock()
    pending = iter(sample)
    exhausted = False
    last_publication_ns = 0

    def count_cells(*args, on_frame=None, **kwargs):
        def count(identity, frame, surface):
            nonlocal last_publication_ns
            accepted = on_frame(identity, frame, surface)
            if (accepted and frame.identity[1] == action
                    and pet._preloader.is_frame_cached(identity, scale, dpr, cap_to_native=cap)):
                with lock:
                    published.add(identity)
                    last_publication_ns = perf_counter_ns()
            return accepted

        return decoder(*args, on_frame=count if on_frame is not None else None, **kwargs)

    def dispatch():
        nonlocal exhausted
        if exhausted:
            return
        # The shared admission queue exposes one candidate per preloader. Use
        # the preloader's full backlog to avoid overflowing its local row queue.
        slots = 12 - math.ceil(pet._preloader.inflight_strip_bytes() / row_bytes)
        for _ in range(slots):
            batch = next(pending, None)
            if batch is None:
                exhausted = True
                return
            (atlas, row), entries = batch
            pet._request_strip_row(action, atlas, row, entries[0][2], scale, dpr, quality, resident=False)

    def done():
        pet.animation_timer.stop()
        dispatch()
        status = resources.metrics()
        return exhausted and not pet._preloader.inflight_strip_bytes() and _drained(status)

    with patch.object(catalog, "decode_strip_batch", count_cells), \
            patch.object(pet, "_resume_visible_playback", lambda: None):
        # showEvent schedules a resume before returning. Process it before measuring.
        pet.window.show()
        QApplication.processEvents()
        pet.animation_timer.stop()
        started_ns = perf_counter_ns()
        completed = _wait_until(done, 20_000, interval_ms=4)

    cells = len(published)
    seconds = (last_publication_ns - started_ns) / 1_000_000_000
    return {
        "useful_cells": cells,
        "expected_cells": len(sample) * 6,
        "seconds": max(0.0, seconds),
        "useful_full_rows_per_second": (cells / 6) / seconds if seconds > 0 else 0.0,
        "completed": completed,
    }


def _private_bytes():
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class MemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("page_fault_count", wintypes.DWORD),
            *[(name, ctypes.c_size_t) for name in (
                "peak_working_set", "working_set", "peak_paged_pool", "paged_pool",
                "peak_nonpaged_pool", "nonpaged_pool", "pagefile", "peak_pagefile", "private"
            )],
        ]

    kernel = ctypes.WinDLL("kernel32")
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    process = kernel.GetCurrentProcess()
    query = ctypes.WinDLL("psapi").GetProcessMemoryInfo
    query.argtypes = [wintypes.HANDLE, ctypes.POINTER(MemoryCounters), wintypes.DWORD]
    counters = MemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    return counters.private if query(process, ctypes.byref(counters), counters.cb) else None


def _drained(metrics):
    return all(metrics[name] == 0 for name in _DRAIN_FIELDS) and metrics.get("spare_strip_bytes", 0) == 0


def _drain_check(pet, resources):
    action = next(iter(_ACTIONS))
    samples = []
    failures = []
    for cycle in range(_DRAIN_CYCLES):
        pet.window.show()
        if pet.stable_form_id != pet.catalog.default_form:
            pet._request_form(pet.catalog.default_form)
        _return_to_idle(pet)
        pet.trigger_action(action)
        if cycle % 2 == 0:
            progressed = _wait_until(lambda: pet.timeline.action == action, 5_000)
        else:
            progressed = _wait_until(
                lambda: resources.metrics()["active_strip_rows"] > 0 or pet.timeline.action == action, 1_000,
                interval_ms=1,
            )
        pet.window.hide()
        drained = _wait_until(lambda: _drained(resources.metrics()), 5_000)
        if not progressed or not drained:
            failures.append(cycle + 1)
        samples.append({"private_bytes": _private_bytes(), **resources.metrics()})

    # Compare quiet cycles after warmup. Bound retained cache and private memory
    # growth independently while allowing a few retained allocator arenas.
    tail = samples[-10:]
    resident = [sample["surface_bytes"] for sample in tail]
    private = [sample["private_bytes"] for sample in tail]
    resident_growth = max(resident[5:]) - max(resident[:5])
    private_growth = None if None in private else max(private[5:]) - max(private[:5])
    return {
        "cycles": len(samples),
        "failed_cycles": failures,
        "surface_growth_bytes": resident_growth,
        "private_growth_bytes": private_growth,
        "max_surface_bytes": max(sample["surface_bytes"] for sample in samples),
        "quiet_samples": samples,
        "passed": not failures and resident_growth <= 16 * _MIB
        and (private_growth is None or private_growth <= 64 * _MIB),
    }


def _benchmark(qapp, args, definition, scratch, dpi):
    addon_atlases = {layer.atlas_id for action in definition.actions if action.key in _ACTIONS
                     for layer in action.layers}
    host = None
    sampler = _NativeSampler() if args.mode == "windows" else None
    dcomp_context = (_dcomp_marker(lambda: getattr(host.primary_instance, "window", None) if host else None)
                     if args.backend == "dcomp" else nullcontext())
    failures = []
    openings = []
    latest = {}
    try:
        store = SettingsStore(scratch / "settings.ini")
        store.save(AppSettings(
            pet_id=definition.pet_id, wander_enabled=False, gaze_enabled=False,
            autonomous_actions_enabled=False, auto_form_switch_enabled=False,
            hover_digits_enabled=True, sound_enabled=args.mode == "windows", scale_percent=100,
            video_decode_mode="webp_only" if args.webp_only else "auto",
            voice_enabled=False, auto_update_check_enabled=False, form_switch_mode="instant",
            relative_x=0.5, relative_y=0.6,
        ))
        with dcomp_context, _observe_guards(addon_atlases) as (counters, conditions):
            host = DesktopPetApplication(
                qapp, settings_store=store, startup_manager=_DisabledStartup(),
                initial_pet_id=definition.pet_id, pet_registry=_Registry(definition),
                auto_check_updates=False, random=Random(314159), hook_factory=_Hook,
                tray_factory=_UIOnlyTray, wallpaper_sync_root=scratch / "wallpaper-test",
                window_factory=lambda catalog: _ObservedWindow(catalog, sampler=sampler, backend=args.backend),
            )
            pet = host.primary_instance
            if pet is None:
                raise Inconclusive("The production PetInstance could not be created")
            conditions.update((host.render_resources._condition, pet._preloader._condition))
            pet.start(startup=True)
            if not _wait_until(lambda: pet.window.isVisible() and _displaying_idle(pet), 10_000):
                raise Inconclusive("No exact startup idle pose reached the shown Qt window")
            if sampler and not _wait_until(lambda: sampler.visible_unfocused(pet.window), 1_000):
                raise Inconclusive("Startup window was not exposed and unfocused on the desktop")
            actual_dpr = pet.window.devicePixelRatioF()
            if abs(actual_dpr - dpi / 100) > 0.005:
                raise Inconclusive(f"Requested {dpi}% DPR but Qt reported {actual_dpr:g}")
            backend = pet.window.presentation_backend
            _emit("environment", dpi=dpi, actual_dpr=actual_dpr, qt_platform=qapp.platformName(),
                  pack_tier=pet.catalog.pack_tier,
                  webp_only=args.webp_only,
                  backend=backend, dcomp_creation_hresult=pet.window.dcomp_creation_hresult,
                  scale_percent=pet.scale_percent, refresh_hz=pet.window.screen().refreshRate(),
                  observation="desktop_markers" if sampler else "offscreen_paint",
                  unfocused_visible=sampler.visible_unfocused(pet.window) if sampler else None,
                  frame_clock=getattr(getattr(host, "_frame_scheduler", None), "backend", "qt"),
                  cache_bytes=host.render_resources.surface_cache.max_bytes,
                  decode_budget_bytes=host.render_resources.decode_budget_bytes,
                  native_qt_worker_ops=_qt_image_workers.image_operations is not None,
                  native_monitor_dpr=args._native_dpr,
                  manifest_sha256=hashlib.sha256((args.addon / "addon.json").read_bytes()).hexdigest(),
                  synthetic_base=args.synthetic_base, logical_cpus=os.cpu_count())
            if backend != args.backend:
                raise Inconclusive(f"Requested {args.backend}, active backend is {backend}")
            if sampler is not None and pet.window.screen().refreshRate() < 59:
                raise Inconclusive("A display with at least 59 Hz refresh is required for native 60-fps observation")
            for action in _ACTIONS:
                if args.action is not None and args.action != action:
                    continue
                form = pet.catalog.form_for_action(action, pet.stable_form_id)
                if form is None or not pet.catalog.is_wide_action(action):
                    raise Inconclusive(f"Production catalog did not recognize {action} as an owned wide action")
                if pet.stable_form_id != form:
                    pet._request_form(form)
                    _return_to_idle(pet)
                opening_poses = _opening_poses(pet, action)
                if _opening_ready(pet, action, opening_poses, all_poses=False):
                    raise Inconclusive(f"{action} cold trial already has cached opening poses")
                metrics = _run_trial(pet, action, sampler, opening_only=False)
                if pet.window.presentation_backend != backend:
                    raise Inconclusive(f"{backend} was lost during {action}")
                rejected = _playback_gates(metrics)
                if not metrics["finished"]:
                    rejected.append("playback_finished")
                if metrics["opening_ms"] is not None:
                    openings.append(metrics["opening_ms"])
                if not _displaying_idle(pet):
                    _return_to_idle(pet)
                pet._prefetch_action_opening(action, row_count=_OPENING_ROWS)
                prepared = _wait_until(lambda: _opening_ready(pet, action, opening_poses, all_poses=True), 5_000)
                metrics["prepared_opening_ms"] = None
                if prepared:
                    prepared_metrics = _run_trial(pet, action, sampler, opening_only=True)
                    if pet.window.presentation_backend != backend:
                        raise Inconclusive(f"{backend} was lost during prepared {action}")
                    metrics["prepared_opening_ms"] = prepared_metrics["opening_ms"]
                    if prepared_metrics["first_frame"] != 0:
                        rejected.append("prepared_opening_frame")
                if metrics["prepared_opening_ms"] is None or metrics["prepared_opening_ms"] > 50:
                    rejected.append("prepared_opening_ms")
                failures.extend(f"{action}:{failure}" for failure in rejected)
                _emit("playback", action=action, dpi=dpi, failures=rejected, **metrics)
                _return_to_idle(pet)
            if not openings or median(openings) > 350:
                failures.append("cold_opening_median")
            if args.action is None:
                for action in _ACTIONS:
                    producer = _saturate(pet, host.render_resources, action)
                    producer_passed = producer["completed"] and producer["useful_cells"] == producer["expected_cells"]
                    if dpi in (175, 200):
                        producer_passed &= producer["useful_full_rows_per_second"] >= 12.5
                    if not producer_passed:
                        failures.append(f"{action}:producer")
                    _emit("producer", action=action, dpi=dpi, passed=producer_passed, **producer)
                drain = _drain_check(pet, host.render_resources)
                if not drain["passed"]:
                    failures.append("retention")
                if drain["private_growth_bytes"] is None:
                    raise Inconclusive("Private memory counters unavailable")
                _emit("drain", dpi=dpi, **drain)
            latest = host.render_resources.metrics()
            if latest["peak_strip_rows"] > latest["strip_workers"]:
                failures.append("strip_concurrency_cap")
            host.shutdown()
            final = host.render_resources.metrics()
            if not host._shutdown_complete:
                failures.append("shutdown_incomplete")
            if not _drained(final) or any(final[name] for name in ("raw_owners", "live_revisions", "surface_bytes")):
                failures.append("shutdown_drain")
            for guard in ("gui_cold_decodes", "gui_budget_waits", "gui_future_waits", "wide_raw_insertions"):
                if counters[guard]:
                    failures.append(guard)
            _emit("dpi_summary", dpi=dpi, cold_median_ms=median(openings) if openings else None,
                  failed_gates=failures, before_shutdown=latest, after_shutdown=final,
                  guard_counts={name: counters[name] for name in (
                      "gui_cold_decodes", "gui_future_waits", "gui_budget_waits", "wide_raw_insertions"
                  )}, desktop_samples=sampler.samples if sampler else None)
    finally:
        if host is not None:
            host.shutdown()
        if sampler is not None:
            sampler.close()
    return 1 if failures else (2 if args.action is not None else 0)


def _parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("surface", "windows"), required=True,
                        help="offscreen Qt raster paint, or explicit visible Windows presentation")
    fixture = parser.add_mutually_exclusive_group(required=True)
    fixture.add_argument("--base", type=Path, help="installed base directory or pet.json")
    fixture.add_argument("--synthetic-base", action="store_true", help="generate a temporary base fixture")
    parser.add_argument("--addon", type=Path, required=True, help="installed UHD wide-spells add-on directory")
    parser.add_argument("--backend", choices=("raster", "dcomp"), default="raster")
    parser.add_argument("--webp-only", action="store_true", help="disable video in the isolated test profile")
    parser.add_argument("--dpi", type=int, choices=_DPIS, action="append",
                        help="restrict to selected DPI measurements, which cannot establish a full PASS")
    parser.add_argument("--action", choices=_ACTIONS,
                        help="measure one spell for diagnosis and omit producer/retention passes")
    parser.add_argument("--_worker-dpi", type=int, choices=_DPIS, help=argparse.SUPPRESS)
    parser.add_argument("--_native-dpr", type=float, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.mode == "surface" and args.backend == "dcomp":
        parser.error("DirectComposition requires --mode windows")
    args.addon = args.addon.resolve()
    if args.base is not None:
        args.base = args.base.resolve()
    return args


def _configure_qt_environment(environment, mode, factor):
    environment["QT_QPA_PLATFORM"] = "offscreen" if mode == "surface" else "windows"
    environment["QT_SCALE_FACTOR"] = str(factor)
    environment.pop("QT_SCREEN_SCALE_FACTORS", None)
    if mode == "windows":
        environment["QT_SCALE_FACTOR_ROUNDING_POLICY"] = "PassThrough"


def _normalized_scale_factor(dpi, native_dpr):
    if not math.isfinite(native_dpr) or native_dpr <= 0:
        raise Inconclusive("Qt primary-screen DPR is unavailable")
    return dpi / (100 * native_dpr)


def _native_primary_dpr():
    """Calibrate Qt's Windows platform without creating a visible widget."""
    environment = os.environ.copy()
    _configure_qt_environment(environment, "windows", 1.0)
    source = (
        "from PySide6.QtWidgets import QApplication\n"
        "app = QApplication([])\n"
        "screen = app.primaryScreen()\n"
        "print(screen.devicePixelRatio() if screen is not None else 'nan')\n"
    )
    try:
        probe = subprocess.run([sys.executable, "-B", "-c", source], env=environment,
                               capture_output=True, text=True, timeout=15, check=True)
        native_dpr = float(probe.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise Inconclusive(f"Could not calibrate the primary Windows screen: {error}") from error
    _normalized_scale_factor(100, native_dpr)
    return native_dpr


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    args = _parse_args(argv)
    if args.mode == "windows" and sys.platform != "win32":
        _emit("inconclusive", reason="Native Windows presentation requires Windows")
        return 2
    if args._worker_dpi is not None:
        # Set the platform explicitly even when inherited environment disagrees.
        # A new process per DPR prevents scaling overrides on production widgets.
        try:
            if args.mode == "windows":
                if args._native_dpr is None:
                    args._native_dpr = _native_primary_dpr()
                factor = _normalized_scale_factor(args._worker_dpi, args._native_dpr)
            else:
                factor = args._worker_dpi / 100
            _configure_qt_environment(os.environ, args.mode, factor)
            with TemporaryDirectory(prefix="desktop-companion-wide-benchmark-") as folder:
                scratch = Path(folder)
                os.environ["APPDATA"] = str(scratch)
                os.environ["LOCALAPPDATA"] = str(scratch)
                qapp = QApplication([sys.argv[0]])
                qapp.setQuitOnLastWindowClosed(False)
                definition = _load_fixture(args.base, args.addon, scratch)
                return _benchmark(qapp, args, definition, scratch, args._worker_dpi)
        except MeasurementFailed as error:
            _emit("failure", dpi=args._worker_dpi, reason=str(error))
            return 1
        except (Inconclusive, OSError, ValueError) as error:
            _emit("inconclusive", dpi=args._worker_dpi, reason=str(error))
            return 2

    selected = tuple(dict.fromkeys(args.dpi or _DPIS))
    worker_options = []
    if args.mode == "windows":
        try:
            worker_options = ["--_native-dpr", str(_native_primary_dpr())]
        except Inconclusive as error:
            _emit("inconclusive", reason=str(error))
            return 2
    statuses = {}
    for dpi in selected:
        try:
            child = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()),
                                    *argv, *worker_options, "--_worker-dpi", str(dpi)], check=False, timeout=240)
            statuses[dpi] = child.returncode
        except subprocess.TimeoutExpired:
            statuses[dpi] = 2
            _emit("inconclusive", dpi=dpi, reason="The DPI worker exceeded the 240-second observation window")
    full = set(selected) == set(_DPIS) and args.action is None
    codes = set(statuses.values())
    if codes - {0, 2}:
        status = 1
    elif full and codes == {0}:
        status = 0
    else:
        status = 2
    _emit("result", status={0: "PASS", 1: "FAIL", 2: "INCONCLUSIVE"}[status], dpi_exit_codes=statuses)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
