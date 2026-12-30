r"""Run one cold process per scenario against the production pet and Qt window.

Example (PowerShell, with a real, read-only UHD pet and wide add-on):

    .venv\Scripts\python.exe -B tools\benchmark_real_load.py --mode windows `
        --base $base --addon $addon --case offerHandkerchief --dpi 175 --scale 100

Use --dual for a second pet playing idle. Repeat with --backend dcomp, or
use --webp-only to exercise image strips even on a video-capable device.
Use --case clock for a visible, unfocused ABBA comparison of Windows power policy.
Surface and synthetic diagnostics never establish visible Windows acceptance.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
import hashlib
import json
import math
import os
from pathlib import Path
from random import Random
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch
import wave

if __package__:
    from . import benchmark_wide_pacing as wide
else:
    import benchmark_wide_pacing as wide
from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from shiyi_desktop_pet.async_preloader import AsyncAtlasPreloader, OpeningBudgetExceeded
from shiyi_desktop_pet.settings import AppSettings, InstanceSettings, SettingsStore
from shiyi_desktop_pet.speech_bubble import SpeechBubbleWindow


def _diagnostic_base(scratch, addon, voice_dir):
    """Use neutral shapes at the source cell dimensions and authored cadence.

    Repeated encoded rows copy the real allocation footprint, not WebP complexity.
    Only the six wide spells use the original add-on strips in this mode.
    """
    path = wide._synthetic_base(scratch, wide.read_addon_metadata(addon))
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["pixelRatio"] = 3.0
    width, height = 1152, 1488
    strip = QImage(width * 8, height, QImage.Format.Format_ARGB32_Premultiplied)
    strip.fill(Qt.GlobalColor.transparent)
    painter = QPainter(strip)
    for column in range(8):
        painter.fillRect(width * column + 160 + column, 12, width - 320, height - 24,
                         QColor(40 + column * 13, 90 + column * 9, 175))
    painter.end()
    template = path.parent / "sample.webp"
    if not strip.save(str(template), "WEBP", 84):
        raise wide.Inconclusive("Could not encode the synthetic UHD strip")
    encoded = template.read_bytes()

    def action(name, role, count, **extra):
        atlas = f"{name}Uhd"
        rows = [f"{name}_{i}.webp" for i in range(math.ceil(count / 8))]
        for filename in rows:
            (path.parent / filename).write_bytes(encoded)
        manifest["atlases"][atlas] = dict(path=rows[0], rowStrips=rows, cellWidth=width, cellHeight=height)
        return dict(label=name, role=role, frameCount=count, **extra,
                    frameDurations=[(17, 17, 16)[i % 3] for i in range(count)],
                    layers=[dict(atlas=atlas, row=0, startColumn=0,
                                 anchorX=width // 2, anchorY=height, hitTest=True)])

    actions = manifest["actions"]
    for form in manifest["forms"].values():
        idle = form["idleAction"]
        actions[idle] = action(idle, "idle", 184, loop=True)
    move = action("moveRight", "move", 479, direction="right", loop=True)
    actions["moveRight"] = move
    actions["moveLeft"] = dict(move, label="moveLeft", direction="left", mirrorOf="moveRight")
    actions["offerHandkerchief"] = action("offerHandkerchief", "interaction", 328)
    default = manifest["forms"]["default"]
    default.update(moveLeftAction="moveLeft", moveRightAction="moveRight")
    default["interactionActions"].append("offerHandkerchief")
    path.write_text(json.dumps(manifest), encoding="utf-8")
    if voice_dir is not None:
        sidecar = json.loads((voice_dir / "voice.json").read_text(encoding="utf-8-sig"))
        clip = next((c for c in sidecar["clips"] if "offerHandkerchief" in c.get("actions", ())
                     and "interaction" in c.get("triggers", ())), None)
        if clip is None or Path(clip["file"]).name != clip["file"]:
            raise wide.Inconclusive("No matching interaction line in voice sidecar")
        clip = dict(clip, actions=["offerHandkerchief"])
        (path.parent / clip["file"]).write_bytes((voice_dir / clip["file"]).read_bytes())
    else:
        clip = dict(id="subtitle", file="voice_subtitle.wav", text="桌面灵伴向你问好。", category="greeting",
                    actions=["offerHandkerchief"], triggers=["interaction"], durationMs=1000)
        with wave.open(str(path.parent / clip["file"]), "wb") as stream:
            stream.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            stream.writeframes(bytes(16000))
    (path.parent / "voice.json").write_text(json.dumps(dict(schemaVersion=1, clips=[clip])), encoding="utf-8")
    return path


class _PowerState(ctypes.Structure):
    _fields_ = [(field, wintypes.DWORD) for field in ("version", "control", "state")]


@contextmanager
def _power_exemption():
    """Experiment only. Restore the actual original policy, even after an error."""
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetCurrentProcess.argtypes = ()
    api.GetCurrentProcess.restype = wintypes.HANDLE
    process = api.GetCurrentProcess()
    for func in (api.GetProcessInformation, api.SetProcessInformation):
        func.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(_PowerState), wintypes.DWORD)
        func.restype = wintypes.BOOL

    def apply(func, state):
        if not func(process, 4, ctypes.byref(state), ctypes.sizeof(state)):
            raise ctypes.WinError(ctypes.get_last_error())

    previous = _PowerState(1, 0, 0)
    apply(api.GetProcessInformation, previous)
    if previous.control & 0x5 == 0x5 and previous.state & 0x5 == 0:
        raise wide.Inconclusive("Process was already exempt before the experiment")
    apply(api.SetProcessInformation, _PowerState(1, 0x5, 0x0))
    try:
        current = _PowerState(1, 0, 0)
        apply(api.GetProcessInformation, current)
        if current.control & 0x5 != 0x5 or current.state & 0x5:
            raise wide.Inconclusive("Requested power policy did not take effect")
        wide._emit("power_active", control=current.control, state=current.state)
        yield
    finally:
        apply(api.SetProcessInformation, previous)
        wide._emit("power_restored", control=previous.control, state=previous.state)


def _spend(ms, visible_windows=()):
    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    timer.timeout.connect(loop.quit)
    with ExitStack() as stack:
        for window in visible_windows:
            connection = window.windowHandle().visibleChanged.connect(loop.quit)
            stack.callback(window.windowHandle().disconnect, connection)
        timer.start(ms)
        loop.exec()
        if timer.isActive():
            raise wide.Inconclusive("A benchmark window changed visibility")


def _distribution(values):
    return {"p50": wide._nearest_rank(values, 0.50), "p95": wide._nearest_rank(values, 0.95),
            "p99": wide._nearest_rank(values, 0.99), "max": max(values, default=None)}


def _sample_metrics(samples, expected):
    intervals = [wide._ms(b.time_ns - a.time_ns) for a, b in zip(samples, samples[1:])]
    return dict(count=len(samples), first=samples[0].index if samples else None,
                exact=len({pose.index for pose in samples if pose.exact}), expected=expected,
                fallbacks=sum(not pose.exact for pose in samples), interval_ms=_distribution(intervals),
                first_second_skips=sum(max(0, b.index - a.index - 1) for a, b in zip(samples, samples[1:])
                                       if b.time_ns - samples[0].time_ns <= 1_000_000_000))


def _opening_second(samples, spec):
    """Count authored poses due in the first second, even if no second sample arrives."""
    expected = spec.frame_index_at(min(1000, spec.cycle_ms) - 1) + 1
    deadline = samples[0].time_ns + 1_000_000_000 if samples else 0
    exact = len({p.index for p in samples if p.exact and 0 <= p.index < expected and p.time_ns < deadline})
    return dict(expected=expected, exact=exact, missed=expected - exact)


def _report(trial, sampler, label, *, action_spec=None, **fields):
    desktop = sampler.observations() if sampler else None
    submitted = _sample_metrics(trial.submitted, trial.expected_poses)
    observed = _sample_metrics(desktop, trial.expected_poses) if desktop is not None else None
    # A sampled idle loop may already be partway through its cycle. Only a
    # triggered action has a known prefix to check against its authored timing.
    if action_spec is not None:
        submitted["opening_second"] = _opening_second(trial.submitted, action_spec)
        if observed is not None:
            observed["opening_second"] = _opening_second(desktop, action_spec)
    wide._emit("trial", phase=label, action=trial.action, submitted=submitted, desktop=observed,
               video_submissions=trial.video_submissions,
               opening_submit_ms=(wide._ms(trial.submitted[0].time_ns - trial.triggered_ns)
                                  if trial.submitted else None),
               opening_visible_ms=wide._ms(desktop[0].time_ns - trial.triggered_ns) if desktop else None,
               selector_ms=_distribution([wide._ms(n) for n in trial.selector_ns]), **fields)
    wide._emit("poses", phase=label, start_ns=trial.triggered_ns,
               submitted=[[p.index, p.time_ns, int(p.exact)] for p in trial.submitted],
               desktop=[[p.index, p.time_ns, int(p.exact)] for p in desktop] if desktop is not None else None)
    if desktop is not None and len(desktop) < min(10, len(trial.submitted)):
        raise wide.Inconclusive("Desktop marker samples unavailable or occluded")


def _cached_prefix_count(pet, action, rows):
    quality = pet._effects_quality()
    scale, dpr, cap = pet.scale_percent, pet.window.devicePixelRatioF(), wide._native_cap(pet, action)
    plan = list(pet.catalog._row_frame_map(action, quality))[:rows]
    keys = [key for atlas, row in plan
            for key in pet.catalog.row_frame_identities(action, atlas, row, quality, canonical=True)]
    return sum(pet._preloader.is_frame_cached(k, scale, dpr, cap_to_native=cap) for k in keys), len(keys)


def _measure(host, args, sampler, stack):
    pet = host.primary_instance
    second = None
    if args.dual:
        placement = InstanceSettings("p_2", pet.catalog.pet_id, relative_x=0.75, relative_y=0.6,
                                     scale_percent=args.scale)
        second = host._create_pet_instance("p_2", pet.catalog.pet_id, placement=placement, activate=False)
    pets = (pet, second) if second else (pet,)
    rows = Counter()
    budget_errors = []
    subtitle = []
    layout = []
    movement = []
    original_cancel = AsyncAtlasPreloader._cancel_opening_group
    original_paint = SpeechBubbleWindow.paintEvent
    original_layout = SpeechBubbleWindow._refresh_font
    original_move = pet._move_window

    def cancel(preloader, error):
        if isinstance(error, OpeningBudgetExceeded):
            budget_errors.append(str(error))
        return original_cancel(preloader, error)

    def paint(bubble, event):
        original_paint(bubble, event)
        if not subtitle and any("\u4e00" <= letter <= "\u9fff" for letter in bubble._text):
            subtitle.append(perf_counter_ns())

    def refresh(bubble):
        start = perf_counter_ns()
        original_layout(bubble)
        if not layout and any("\u4e00" <= letter <= "\u9fff" for letter in bubble._text):
            layout.append(wide._ms(perf_counter_ns() - start))

    def move(position):
        original_move(position)
        movement.append(perf_counter_ns())

    stack.enter_context(patch.object(AsyncAtlasPreloader, "_cancel_opening_group", cancel))
    stack.enter_context(patch.object(SpeechBubbleWindow, "paintEvent", paint))
    stack.enter_context(patch.object(SpeechBubbleWindow, "_refresh_font", refresh))
    stack.enter_context(patch.object(pet, "_move_window", move))
    for instance in pets:
        decode = instance.catalog.decode_strip_batch

        def count(action, atlas, row, *args, _decode=decode, **kwargs):
            rows[str(action)] += 1
            return _decode(action, atlas, row, *args, **kwargs)

        stack.enter_context(patch.object(instance.catalog, "decode_strip_batch", count))
    if second:
        # Keep the primary's diagnostic desktop marker unambiguous. The
        # second window is measured independently at Qt submission only.
        other_idle = second.catalog.idle_action_for(second.stable_form_id)
        other_spec = second.catalog.spec(other_idle)
        secondary = wide._Trial(other_idle, other_spec.frame_count, other_spec.cycle_ms)
        second.window.sampler = None
        second.window._exact = second.window.current_frame.identity[3] == 0
        stack.enter_context(wide._watch_playback(second, secondary, None))
        second.start(startup=True)
    idle = pet.catalog.idle_action_for(pet.stable_form_id)
    scheduler = getattr(host, "_frame_scheduler", None)
    cache = host.render_resources.surface_cache
    focus_errors = []
    lateness = []

    if args.case == "clock":
        tick = pet._tick_playback

        def on_tick(runtime, surface_arrived):
            if not surface_arrived and pet._animation_deadline is not None:
                lateness.append(wide._ms(host._clock.nsecsElapsed() - pet._animation_deadline * 1_000_000))
            return tick(runtime, surface_arrived)

        stack.enter_context(patch.object(pet, "_tick_playback", on_tick))

    def secondary_samples(since):
        if second is None:
            return None
        samples = [p for p in secondary.submitted if p.time_ns >= since]
        return dict(_sample_metrics(samples, secondary.expected_poses),
                    cached_idle=_cached_prefix_count(second, other_idle, 999))

    def check_visibility():
        if sampler and not all(sampler.visible_unfocused(p.window) for p in pets):
            focus_errors.append(perf_counter_ns())

    def observe_idle(phase, *, startup=False):
        spec = pet.catalog.spec(idle)
        trial = wide._Trial(idle, spec.frame_count, spec.cycle_ms)
        before = rows.copy()
        with wide._watch_playback(pet, trial, sampler):
            trial.triggered_ns = perf_counter_ns()
            # Observing an already running idle loop doesn't restart its timeline.
            if not startup:
                trial.start_ns = trial.triggered_ns
            if startup:
                pet.window._exact = pet.window.current_frame.identity[3] == 0
                pet.start(startup=True)
                if not wide._wait_until(lambda: all(p.window.isVisible() and wide._displaying_idle(p) for p in pets),
                                        10_000):
                    raise wide.Inconclusive("Startup idle never appeared")
                if sampler and not wide._wait_until(lambda: sampler.visible_unfocused(pet.window), 1000):
                    raise wide.Inconclusive("Window must be exposed, unfocused and on the desktop")
            check_visibility()
            lateness.clear()
            _spend(spec.cycle_ms, [p.window for p in pets] if args.case == "clock" else ())
            if len(trial.submitted) < 2:
                raise wide.MeasurementFailed("Idle did not animate")
            _report(trial, sampler, phase, row_decodes=dict(rows - before), resident_bytes=cache.resident_bytes,
                    cached_idle=_cached_prefix_count(pet, idle, 999), secondary=secondary_samples(trial.triggered_ns))
            if args.case == "clock":
                if not lateness or getattr(scheduler, "backend", None) != "waitable":
                    raise wide.Inconclusive("No sustained waitable-timer observation")
                wide._emit("clock", phase=phase, gui_lateness_ms=_distribution(lateness), samples=len(lateness))

    observe_idle("startup", startup=True)
    clock = getattr(scheduler, "backend", "qt")
    actual = pet.window.devicePixelRatioF()
    screen = pet.window.screen()
    wide._emit("environment", qt_platform=QApplication.platformName(), backend=pet.window.presentation_backend,
               frame_clock=clock, requested_dpi=args.dpi, actual_dpr=actual, refresh_hz=screen.refreshRate(),
               scale_percent=pet.scale_percent, dual=bool(second), cache_bytes=cache.max_bytes,
               observation="desktop_markers" if sampler else "offscreen_paint", resident_bytes=cache.resident_bytes,
               unfocused_visible=sampler.visible_unfocused(pet.window) if sampler else None,
               dcomp_creation_hresult=pet.window.dcomp_creation_hresult)
    if any(p.window.presentation_backend != args.backend or abs(p.window.devicePixelRatioF() - args.dpi / 100) > 0.005
           or p.scale_percent != args.scale for p in pets):
        raise wide.Inconclusive("Backend, scale or DPR mismatch")
    if sampler and screen.refreshRate() < 59:
        raise wide.Inconclusive("Display refresh below 59 Hz")
    monitor = QTimer()
    monitor.timeout.connect(check_visibility)
    if sampler:
        monitor.start(125)
    stack.callback(monitor.stop)
    if args.case == "clock":
        if clock != "waitable" or not sampler:
            raise wide.Inconclusive("ABBA needs Windows desktop markers and the native waitable timer")
        for index, policy in enumerate("ABBA"):
            check_visibility()
            if focus_errors:
                raise wide.Inconclusive("Window was not continuously unfocused and visible")
            with ExitStack() as policy_stack:
                if policy == "B":
                    policy_stack.enter_context(_power_exemption())
                observe_idle(f"{index + 1}-{policy}")
    elif args.case == "idle":
        observe_idle("warm")
    else:
        action = args.case
        form = pet.catalog.form_for_action(action, pet.stable_form_id)
        if form is None:
            raise wide.Inconclusive(f"Unavailable action {action}")
        if form != pet.stable_form_id:
            pet._request_form(form)
            wide._return_to_idle(pet)
            idle = pet.catalog.idle_action_for(pet.stable_form_id)
            observe_idle("form_idle")
        cached, prefix = _cached_prefix_count(pet, action, 4 if action in wide._ACTIONS else 2)
        idle_cached, idle_total = _cached_prefix_count(pet, idle, 999)
        before = rows.copy()
        spec = pet.catalog.spec(action)
        trial = wide._Trial(action, spec.frame_count, spec.cycle_ms)
        fallback_before = pet._fallback_presentation_count
        resident_before = cache.resident_bytes
        with wide._watch_playback(pet, trial, sampler):
            trial.triggered_ns = perf_counter_ns()
            pet.trigger_action(action)
            opened = wide._wait_until(lambda: bool(trial.start_ns and trial.submitted or budget_errors), 5000)
            finished = opened and not budget_errors and trial.wait(lambda: bool(trial.end_ns), spec.cycle_ms + 3000)
            _report(trial, sampler, "cold" if not cached else "partially_cached", action_spec=spec,
                    cached_opening=[cached, prefix], cached_idle=[idle_cached, idle_total],
                    resident_before=resident_before, resident_after=cache.resident_bytes,
                    completed=finished, row_decodes=dict(rows - before), opening_budget_errors=budget_errors,
                    playback_fallbacks=pet._fallback_presentation_count - fallback_before,
                    first_cjk_paint_ms=wide._ms(subtitle[0] - trial.triggered_ns) if subtitle else None,
                    first_cjk_layout_reanchor_ms=layout[0] if layout else None,
                    secondary=secondary_samples(trial.triggered_ns),
                    movement_samples=len(movement),
                    movement_interval_ms=_distribution([wide._ms(b - a) for a, b in zip(movement, movement[1:])]))
        if not finished:
            raise wide.MeasurementFailed(f"{action} did not complete")
        if action == "offerHandkerchief" and (not subtitle or subtitle[0] < trial.triggered_ns):
            raise wide.Inconclusive("A first Chinese subtitle paint was not observed for this action")
    check_visibility()
    if focus_errors or any(p.window.presentation_backend != args.backend for p in pets):
        raise wide.Inconclusive("Focus, exposure or backend changed during measurement")
    if budget_errors:
        raise wide.MeasurementFailed("OpeningBudgetExceeded")
    if second and len({p.index for p in secondary.submitted}) < 2:
        raise wide.MeasurementFailed("The second pet did not animate")


def _run(args, scratch):
    qapp = QApplication([sys.argv[0]])
    qapp.setQuitOnLastWindowClosed(False)
    base = args.base or _diagnostic_base(scratch, args.addon, args.voice_source)
    definition = wide._load_fixture(base, args.addon, scratch)
    if definition.pet_id != "nangongwan3d":
        raise wide.Inconclusive("This scenario expects nangongwan3d")
    idle = next(form.idle_action for form in definition.forms if form.key == definition.default_form)
    idle_action = next(action for action in definition.actions if action.key == idle)
    atlas = next(a for a in definition.atlases if a.key == idle_action.layers[0].atlas_id)
    if (atlas.cell_width, atlas.cell_height) != (1152, 1488) or not atlas.row_strips:
        raise wide.Inconclusive("Expected a UHD idle atlas with 1152 x 1488 strip cells")
    wide._emit("fixture", synthetic_base=args.synthetic_base, case=args.case, webp_only=args.webp_only,
               pack_tier=definition.pack_tier,
               voice="sidecar" if args.voice_source else ("generated" if args.synthetic_base else "installed"),
               manifest_sha256=hashlib.sha256(definition.manifest_path.read_bytes()).hexdigest(),
               addon_sha256=hashlib.sha256((args.addon / "addon.json").read_bytes()).hexdigest())
    store = SettingsStore(scratch / "settings.ini")
    store.save(AppSettings(pet_id=definition.pet_id, wander_enabled=False, gaze_enabled=False,
                           autonomous_actions_enabled=False, auto_form_switch_enabled=False,
                           form_switch_mode="instant", video_decode_mode="webp_only" if args.webp_only else "auto",
                           voice_enabled=args.mode == "windows",
                           sound_enabled=args.mode == "windows", voice_subtitles_enabled=True,
                           voice_autoplay_enabled=True, scale_percent=args.scale, auto_update_check_enabled=False,
                           relative_x=0.28 if args.dual else 0.5, relative_y=0.6))
    with ExitStack() as stack:
        sampler = wide._NativeSampler() if args.mode == "windows" else None
        if sampler:
            stack.callback(sampler.close)
        host = None
        if args.backend == "dcomp":
            stack.enter_context(wide._dcomp_marker(lambda: host.primary_instance.window if host else None))
        host = wide.DesktopPetApplication(
            qapp, settings_store=store, startup_manager=wide._DisabledStartup(),
            initial_pet_id=definition.pet_id, pet_registry=wide._Registry(definition),
            auto_check_updates=False, random=Random(314159), hook_factory=wide._Hook, tray_factory=wide._UIOnlyTray,
            wallpaper_sync_root=scratch / "wallpaper-test",
            window_factory=lambda catalog: wide._ObservedWindow(catalog, sampler=sampler, backend=args.backend),
        )
        try:
            _measure(host, args, sampler, stack)
        finally:
            for instance in host.instances.values():
                instance.window.hide()
            hidden = wide._wait_until(lambda: wide._drained(host.render_resources.metrics()), 5000)
            host.shutdown()
            final = host.render_resources.metrics()
            passed = hidden and host._shutdown_complete and wide._drained(final) and not any(
                final[k] for k in ("raw_owners", "live_revisions", "surface_bytes"))
            wide._emit("drain", hidden=hidden, shutdown_complete=host._shutdown_complete,
                       passed=passed, after_shutdown=final)
        if not passed:
            raise wide.MeasurementFailed("Failed hide or shutdown drain")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("windows", "surface"), required=True)
    parser.add_argument("--case", choices=("idle", "clock", "moveLeft", "moveRight", "offerHandkerchief",
                                           *wide._ACTIONS), required=True)
    parser.add_argument("--backend", choices=("raster", "dcomp"), default="raster")
    parser.add_argument("--webp-only", action="store_true", help="disable video in the isolated test profile")
    parser.add_argument("--dpi", type=int, choices=(100, 175, 200), default=175)
    parser.add_argument("--scale", type=int, choices=(100, 150, 200), default=100)
    parser.add_argument("--dual", action="store_true")
    fixture = parser.add_mutually_exclusive_group(required=True)
    fixture.add_argument("--base", type=Path)
    fixture.add_argument("--synthetic-base", action="store_true")
    parser.add_argument("--voice-source", type=Path, help="optional voice sidecar for the synthetic base")
    parser.add_argument("--addon", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.mode == "surface" and (args.case == "clock" or args.backend == "dcomp"):
        parser.error("Power policy and DComp require --mode windows")
    if args.base and args.voice_source:
        parser.error("An installed base uses its own voice pack")
    try:
        if args.mode == "windows" and sys.platform != "win32":
            raise wide.Inconclusive("Native measurement requires Windows")
        native = wide._native_primary_dpr() if args.mode == "windows" else 1.0
        wide._configure_qt_environment(os.environ, args.mode, wide._normalized_scale_factor(args.dpi, native))
        with TemporaryDirectory(prefix="desktop-companion-real-load-") as folder:
            os.environ["APPDATA"] = os.environ["LOCALAPPDATA"] = folder
            _run(args, Path(folder))
    except wide.MeasurementFailed as error:
        wide._emit("failure", reason=str(error))
        return 1
    except (wide.Inconclusive, OSError, ValueError) as error:
        wide._emit("inconclusive", reason=str(error))
        return 2
    wide._emit("complete", diagnostic_only=args.mode == "surface" or args.synthetic_base)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
