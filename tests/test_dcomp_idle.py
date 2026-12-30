"""Timing, ownership and failure paths for compositor-driven idle playback."""

from __future__ import annotations

import ctypes as C
from dataclasses import replace
import sys
from threading import Lock
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import Mock
from weakref import WeakSet

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage
from PySide6.QtWidgets import QWidget

from shiyi_desktop_pet import _dcomp_idle as idle, _dcomp_presenter as dcomp
from shiyi_desktop_pet.animation_player import AnimationTimeline
from shiyi_desktop_pet.models import ActionRole, AnimationSpec
from shiyi_desktop_pet.pet_window import PetWindow
from shiyi_desktop_pet.playback_coordinator import PlaybackCoordinator


@pytest.mark.parametrize("target", [(336, 364), (518, 669), (576, 744)])
def test_idle_strip_uses_only_the_committed_upright_mapping(target):
    # Source images can be capped at the pack's native resolution.
    pose = replace(_pose(size=(576, 744)), video=None)
    display = object.__new__(dcomp.DCompPresenter)
    display._closed = display._geometry_dirty = display._commit_pending = False
    display._visible = display._video_support_enabled = True
    display._video_shader_failed = False
    display._visual_hwnd = 1
    display._dcomp_dev = C.c_void_p(42)
    display._sc_size = pose.size
    display._last_rect = (13, 29, *target)
    display._idle_atlas = Mock(motion={})
    display._idle_atlas.matches.return_value = True
    display._idle_atlas.can_play.return_value = True
    sx, sy = (end / start for end, start in zip(target, pose.size, strict=True))
    expected = (sx, 0., 0., sy, 0., 0.)
    for matrix in (None, (-sx, 0., 0., sy, target[0], 0.), (sx, 0., 0., sy, 0., 1.),
                   (sx, 0., 0., sy + .01, 0., 0.)):
        display._last_matrix = matrix
        assert not display.can_play_idle(pose)
    display._last_matrix = expected
    assert display.can_play_idle(pose)
    assert display.can_play_idle(replace(pose, video=object())) is (pose.size == target)
    display._commit_pending = True
    assert not display.can_play_idle(pose)
    display._commit_pending = False
    display._geometry_dirty = True
    assert not display.can_play_idle(pose)
    display._geometry_dirty = False
    display._last_rect = (13, 29, target[0] + 1, target[1])
    assert not display.can_play_idle(pose)


@pytest.mark.parametrize("problem", [
    None, "superseded", "retired", "resolved", "video", "cell", "quality", "other", "short", "resize", "unconfirmed",
])
def test_automatic_first_cell_needs_an_exact_confirmed_click(sheet, monkeypatch, problem):
    clip, calls = _clip_setup(sheet, monkeypatch)
    clip = _at(clip, 0)
    atlas = idle.IdleAtlas(clip, None, None)
    player = SimpleNamespace(video=clip.video, target=clip.first)
    window = SimpleNamespace(
        _video=player, _dispatching_single_click=True, _scale_preview=False,
        _catalog=SimpleNamespace(pet_id="pet"), _dcomp=SimpleNamespace(_saved_idle=atlas),
    )
    atlas.preview = object()
    atlas.primer = Mock(written=40)
    if problem == "superseded":
        window._dcomp._saved_idle = None
    elif problem == "retired":
        atlas.retired = True
    elif problem == "resolved":
        atlas.preview = None
    elif problem == "video":
        player.video = object()
    elif problem == "cell":
        player.target += 1
    elif problem == "short":
        atlas.primer.written = 3
    elif problem == "resize":
        window._scale_preview = True
    elif problem == "unconfirmed":
        window._dispatching_single_click = False
    try:
        stamp = PetWindow.confirmed_click_clock(
            window, "other" if problem == "other" else "act", "low" if problem == "quality" else "full", .75,
        )
        assert not calls
        if problem is None:
            assert stamp.start_on_commit and stamp.stretch == .75
        else:
            assert stamp is None
    finally:
        atlas.close()


def test_short_prefix_belongs_only_to_frame_zero_of_a_confirmed_preview(sheet, monkeypatch):
    clip, _ = _clip_setup(sheet, monkeypatch)
    stamp = replace(clip.clock, start_on_commit=True)
    confirmed = _at(replace(clip, clock=stamp), 0)
    first = _at(clip, 0)
    sheet = idle.IdleAtlas(first, None, None)
    sheet.primer = worker = Mock(written=3)
    try:
        sheet.preview = object()
        assert not sheet.can_play(confirmed)
        worker.written = 4
        assert sheet.can_play(confirmed)
        assert not sheet.can_play(first) and not sheet.can_play(_at(confirmed, 1))
        sheet.preview = None
        assert not sheet.can_play(confirmed)
        worker.written = 19
        assert not sheet.can_play(first)
        worker.written = 20
        assert sheet.can_play(first)
    finally:
        sheet.close()


@pytest.mark.parametrize("speed", [.75, 1., 1.25])
def test_confirmed_click_uses_relative_start_once_then_extends_on_the_regular_clock(sheet, monkeypatch, speed):
    from threading import Event

    clip, calls = _clip_setup(sheet, monkeypatch)
    stamp = replace(clip.clock, stretch=speed, start_on_commit=True)
    atlas = idle.IdleAtlas(clip, None, None)
    atlas.primer = Mock(written=40)
    atlas.primer.is_alive.return_value = True
    atlas.preview = gate = Event()
    try:
        atlas.play(None, None, None, _at(replace(clip, clock=stamp), 0))
        assert gate.is_set() and atlas.through == 40 and atlas.clock is stamp
        assert [label for _, _, label, _ in calls].count("Commit(idle)") == 1
        assert all(label != "SetAbsoluteBeginTime" for _, _, label, _ in calls)
        assert [args[0] for _, _, label, args in calls if label == "AddCubic"].count(0) == 2
        first_visual = atlas.visual
        calls.clear()
        steady = replace(clip, clock=replace(clip.clock, origin_ms=23., stretch=speed))
        atlas.play(None, None, None, _at(steady, 1))
        assert atlas.visual is first_visual and not calls and atlas.clock is steady.clock
        atlas.primer.written = 89
        atlas.play(None, None, None, _at(steady, 31))
        assert [label for _, _, label, _ in calls].count("SetAbsoluteBeginTime") == 2
        assert atlas.visual is not first_visual and atlas.through == 89 and atlas.clock is steady.clock
    finally:
        atlas.close()


@pytest.mark.parametrize("issue", [None, "late query", "unsupported", "zero clock", "bad rate", "past", "too late"])
def test_click_start_prediction_uses_only_a_fresh_upcoming_frame(monkeypatch, issue):
    device = C.c_void_p(42)
    calls = []

    def stats(ptr, slot, name, types, output):
        assert ptr is device and slot == 5 and name == "GetFrameStatistics"
        calls.append(slot)
        if issue == "unsupported":
            raise OSError("unsupported")
        fields = C.cast(output, C.POINTER(idle._FrameStatistics)).contents
        fields.numerator, fields.denominator = 160, 0 if issue == "bad rate" else 1
        fields.frequency = 0 if issue == "zero clock" else 10_000_000
        fields.current = 30_000_000
        fields.next = fields.current + {"past": -1000, "too late": 190_000}.get(issue, 112_000)

    times = iter([1_000_000_000, 1_001_000_000 if issue == "late query" else 1_000_020_000])
    monkeypatch.setattr(idle, "_call", stats)
    monkeypatch.setattr(idle, "perf_counter_ns", lambda: next(times))
    guess = idle._estimated_start_ns(device)
    assert calls == [5]
    assert guess == (1_011_210_000 if issue is None else None)


def test_click_timing_adjustment_only_follows_the_committed_action(monkeypatch):
    from shiyi_desktop_pet import pet_window as windows

    atlas = SimpleNamespace(
        clock=idle.IdleClock(0, 1., 0, 901_000_000, start_on_commit=True),
        active=True, retired=False, key=(("pet", "act", "full"),),
    )
    win = SimpleNamespace(_dcomp=SimpleNamespace(_idle_atlas=atlas), _dispatching_single_click=True)
    monkeypatch.setattr(windows, "perf_counter_ns", lambda: 892_000_000)
    delay = PetWindow.confirmed_click_delay_ms
    assert delay(win, "act") == 9 and delay(win, "other") == 0
    atlas.retired = True
    assert delay(win, "act") == 0
    atlas.retired = False
    atlas.clock = replace(atlas.clock, start_on_commit=False)
    assert delay(win, "act") == 0
    atlas.clock = replace(atlas.clock, start_on_commit=True)
    win._dispatching_single_click = False
    assert delay(win, "act") == 0
    win._dispatching_single_click = True
    monkeypatch.setattr(windows, "perf_counter_ns", lambda: 923_000_000)
    assert delay(win, "act") == 0


@pytest.mark.parametrize("hr", [0, -1, -2005270523])
def test_click_flush_is_detached_and_committed_at_most_once(sheet, monkeypatch, hr):
    from threading import Event

    loop, pose, calls, _ = sheet
    clip, _ = _clip_setup(sheet, monkeypatch)
    loop.captured.update(range(pose.spec.frame_count))
    loop.play(None, None, None, pose)
    presenter = object.__new__(dcomp.DCompPresenter)
    presenter._idle_atlas = loop
    presenter._commit = Mock(return_value=hr)
    presenter._saved_idle = spare = idle.IdleAtlas(clip, None, None)
    spare.preview = gate = Event()
    spare.primer = worker = Mock(preview_ready=False)
    calls.clear()
    try:
        presenter._commit_preview(spare)
        presenter._commit.assert_not_called()
        worker.preview_ready = True
        if hr == -2005270523:
            with pytest.raises(OSError):
                presenter._commit_preview(spare)
        else:
            presenter._commit_preview(spare)
        if hr == 0:
            presenter._commit_preview(spare)
            assert presenter._saved_idle is spare and spare.surface
        else:
            assert presenter._saved_idle is None and not spare.surface
            worker.cancel.assert_called_once_with()
        presenter._commit.assert_called_once_with()
        assert not calls and not gate.is_set() and not spare.active
        assert presenter._idle_atlas is loop and loop.active
    finally:
        presenter.discard_preview()


def test_both_native_idle_helpers_are_optional(monkeypatch):
    monkeypatch.setattr(idle, "_native_track", object())
    monkeypatch.setattr(idle, "_native_alpha", None)
    assert not idle.native_idle_available()
    monkeypatch.setattr(idle, "_native_alpha", object())
    assert idle.native_idle_available()
    monkeypatch.setattr(idle, "_native_track", None)
    assert not idle.native_idle_available()


def _pose(*, size=(48, 60), count=5):
    durations = (17, 17, 16, 17, 16) if count == 5 else None
    spec = AnimationSpec(0, count, 17, None, frame_durations=durations)
    frame = SimpleNamespace(identity=("pet", "idle", "full", 2, ""), canonical_x_flipped=False)
    return idle.IdlePose(frame, object(), object(), 107, spec, size, idle.IdleClock(0, 1, 0, 0))


@pytest.mark.parametrize("size,count", [((672, 868), 184), ((672, 868), 300), ((2, 3), 512)])
def test_idle_sheet_keeps_all_cells_distinct_and_inside_device_limits(size, count):
    pitch, stride = size[0] + 2, size[1] + 2
    columns, width, height = idle._layout(size, count)
    assert (width, height) == (columns * pitch, ((count + columns - 1) // columns) * stride)
    assert max(width, height) <= 16384
    assert idle._layout((0, 100), count) is None
    assert idle._layout(size, 1) is None
    assert idle._layout(size, 513) is None
    assert idle._layout((16385, 100), 4) is None
    assert idle._layout((8192, 8192), 512) is None


@pytest.mark.parametrize("size,count", [((840, 1085), 300), ((1176, 1519), 184), ((1344, 1736), 184)])
def test_enlarged_cells_can_share_a_virtual_surface_beyond_one_texture(size, count):
    columns, width, height = idle._layout(size, count)
    assert 16384 < max(width, height) <= idle._MAX_SHEET
    assert width == columns * (size[0] + 2)
    assert height == ((count + columns - 1) // columns) * (size[1] + 2)
    assert (width // 256 + 1) * (height // 256 + 1) * 256 * 256 * 5 < 2400 * idle._MIB


def test_memory_check_reserves_headroom_across_presenters(monkeypatch):
    mib = 1024 * 1024
    live = []
    info = [4096, 1024]
    monkeypatch.setattr(idle, "_reservations", WeakSet())
    monkeypatch.setattr(idle, "query_interface", lambda *args: object())
    monkeypatch.setattr(idle, "release", live.append)

    def query(ptr, slot, name, types, *args):
        if slot == 10:
            args[0]._obj.dedicated_video_memory = 4096 * mib
            return
        node, segment, data = args
        assert (slot, node, segment) == (14, 0, 0)
        data._obj[:2] = [n * mib for n in info]

    monkeypatch.setattr(idle, "_call", query)
    assert idle._can_reserve(None, 819 * mib)
    assert not idle._can_reserve(None, 820 * mib)
    info[1] = 3072
    assert not idle._can_reserve(None, 512 * mib)
    assert len(live) == 3
    info[1] = 1024
    first = object.__new__(idle.IdleAtlas)
    first.reserved = 800 * mib
    idle._reservations.add(first)
    assert not idle._can_reserve(None, 300 * mib)
    assert idle._can_reserve(None, 200 * mib)


@pytest.mark.parametrize("width", [1, 7, 8, 13, 32, 67, 672])
def test_click_mask_uses_every_nonzero_alpha_and_ignores_stride_padding(monkeypatch, width):
    height, pitch = 5, width * 4 + 12
    data = bytearray([255]) * (height * pitch)
    alphas = (0, 1, 0, 2, 127, 0, 128, 255, 0)
    for y in range(height):
        for x in range(width):
            start = y * pitch + x * 4
            data[start:start + 4] = bytes((0, 0, 0, alphas[(x + y) % len(alphas)]))
    image = QImage(data, width, height, pitch, QImage.Format.Format_ARGB32_Premultiplied)
    atlas = object.__new__(idle.IdleAtlas)
    atlas.size = atlas._mask_size = width, height
    baseline = bytes(data)
    for pack in (idle._native_alpha, None):
        monkeypatch.setattr(idle, "_native_alpha", pack)
        alpha = atlas.alpha_mask(image)
        assert alpha.format() == QImage.Format.Format_MonoLSB
        for y in range(height):
            for x in range(width):
                assert alpha.pixelIndex(x, y) == bool(alphas[(x + y) % len(alphas)])
        assert data == baseline


def test_idle_speed_change_keeps_elapsed_source_time_and_resets_on_new_clip(monkeypatch):
    timeline = AnimationTimeline()
    timeline.start("idle", 100)
    player = PlaybackCoordinator(SimpleNamespace(), timeline)
    wall = 1100
    app = SimpleNamespace(
        _settings=SimpleNamespace(animation_speed="normal"),
        _now_ms=lambda: wall,
        catalog=SimpleNamespace(spec=lambda _: _pose().spec),
    )
    monkeypatch.setattr("time.perf_counter_ns", lambda: (wall + 5678) * 1_000_000)
    assert player.idle_clock(app) is None
    for speed, stretch, elapsed in (("normal", 1, 1000), ("fast", .75, 1000), ("slow", 1.25, 2000)):
        app._settings.animation_speed = speed
        assert player.adjusted_time(app, wall) == 100 + elapsed
        clock = player.idle_clock(app)
        assert clock is player.idle_clock(app)
        assert clock.stretch == stretch
        assert (clock.sampled_ns - clock.start_ns) / (1_000_000 * stretch) == elapsed
        if speed == "fast":
            wall += 750
    timeline.start("idle", wall)
    assert player.idle_clock(app) is None
    assert player.adjusted_time(app, wall) == wall
    assert player.idle_clock(app).origin_ms == wall


def test_absolute_start_retries_after_a_delayed_counter_read(monkeypatch):
    samples = iter((0, 400_000_000, 750_000_000, 750_000_000))
    monkeypatch.setattr(idle, "perf_counter_ns", lambda: next(samples))

    def write(output, value):
        output._obj.value = value
        return 1

    kernel = SimpleNamespace(
        QueryPerformanceFrequency=lambda p: write(p, 10_000_000),
        QueryPerformanceCounter=lambda p: write(p, 77_500_000),
    )
    monkeypatch.setattr(C, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    assert idle.IdleClock(0, 1, 0, 0).begin_ticks(.4) == 74_000_000


@pytest.fixture
def sheet(monkeypatch):
    pointers = iter(range(1, 100))
    releases = []
    calls = []
    monkeypatch.setattr(idle, "_reservations", WeakSet())
    monkeypatch.setattr(idle, "_can_reserve", lambda *args: True)
    monkeypatch.setattr(idle, "_make", lambda *args: C.c_void_p(next(pointers)))
    monkeypatch.setattr(idle, "_native_track", None)
    monkeypatch.setattr(idle, "_native_rate", None)
    monkeypatch.setattr(idle, "_native_repeat", None)
    monkeypatch.setattr(idle, "_native_clip", None)
    monkeypatch.setattr(idle, "_native_opening", None)
    monkeypatch.setattr(idle.IdleClock, "begin_ticks", lambda self, period: 1234)

    def release(p):
        if p:
            assert p.value not in releases
            releases.append(p.value)
            p.value = None

    def call(ptr, slot, label, types=(), *args):
        calls.append((ptr.value if ptr else 0, slot, label, args))

    monkeypatch.setattr(idle, "release", release)
    monkeypatch.setattr(idle, "_call", call)
    monkeypatch.setattr(idle, "_native_copy", None)
    pose = _pose()
    atlas = idle.IdleAtlas(pose, None, None)
    yield atlas, pose, calls, releases
    atlas.close()
    assert atlas not in idle._reservations
    assert not atlas.surface and not atlas.active


def test_background_idle_requests_do_not_retarget_or_evict_foreground_work(monkeypatch):
    from shiyi_desktop_pet import async_preloader as loading

    queue = loading.AsyncAtlasPreloader()
    monkeypatch.setattr(queue, "_wake_worker", Mock())
    render = Mock()
    try:
        queue.request_frame("opening", render, 125, 1.75, urgent=True)
        epoch = queue._target_version
        queue.request_frame("wrong size", render, 75, 1.75, idle_lookahead=True)
        queue.request_frame("capped", render, 125, 1.75, cap_to_native=True, idle_lookahead=True)
        assert queue._target_version == epoch and list(queue._urgent) == [("opening", 125, 1750, False)]
        assert not queue._lookahead
        queue.request_frame("idle", render, 125, 1.75, idle_lookahead=True)
        assert list(queue._lookahead) == [("idle", 125, 1750, False)]
        for i in range(loading._MAX_LOOKAHEAD):
            queue.request_frame(i, render, 125, 1.75)
        before = tuple(queue._lookahead)
        queue.request_frame("extra", render, 125, 1.75, idle_lookahead=True)
        assert tuple(queue._lookahead) == before and queue._target_version == epoch
        render.assert_not_called()
    finally:
        queue.shutdown()


@pytest.mark.parametrize("condition", ["ok", "other cache", "budget", "mask", "pixels", "large"])
def test_native_idle_preload_needs_exact_pixels_and_spare_space(monkeypatch, condition):
    from functools import partial

    from shiyi_desktop_pet._idle_primer import StripPrimer

    count = 33 if condition == "large" else 7
    spec = AnimationSpec(0, count, 180, None)
    picture = QImage(31, 23, QImage.Format.Format_ARGB32_Premultiplied)
    picture.fill(0)
    frame = SimpleNamespace(
        image=picture, body_image=picture, mirrored=False, canonical_x_flipped=False,
        identity=("pet", "idle", "full", 0, ()),
    )
    pool = SimpleNamespace(max_bytes=100_000, bytes_used=90_000 if condition == "budget" else 0)
    queue = Mock(surface_cache=object() if condition == "other cache" else pool)
    catalog = Mock(has_video=False)
    catalog.definition.return_value = SimpleNamespace(
        role=ActionRole.IDLE, spec=spec, layers=(SimpleNamespace(frame_map=None),),
    )
    catalog.caps_strip_surface.return_value = True
    catalog.video_cell.return_value = None
    catalog.frame_request_key.side_effect = lambda action, ix, quality: (action, ix, quality)
    win = SimpleNamespace(
        _dcomp=Mock(), _catalog=catalog, _video=None, _video_decode_mode="auto", _closing=False,
        _is_media_blocked=lambda: False, _scale_preview=False, _scale_percent=125, devicePixelRatioF=lambda: 1.75,
        _strip_primer=None, _surface_cache=pool, _use_window_mask=condition == "mask",
    )
    win._prime_idle_strip = partial(PetWindow._prime_idle_strip, win)
    monkeypatch.setattr(StripPrimer, "start", Mock())
    assert not PetWindow.prepare_idle_strip(win, frame, picture, _pose().clock, native=True, preloader=queue)
    pose = win._idle_pose
    if condition == "pixels":
        pose = replace(pose, size=(30, 23))
    primer = pose.prime(pose, Mock(uses_scaled_cells=False)) if pose.prime else None
    if condition != "ok":
        assert primer is None and win._strip_primer is None
        queue.request_frame.assert_not_called()
        return
    assert primer is win._strip_primer and primer._max_wait == .25
    assert primer._keys == tuple((("idle", ix, "full"), 125, 1750, True) for ix in range(count))
    assert queue.request_frame.call_count == count
    for ix, call in enumerate(queue.request_frame.call_args_list):
        identity, render, scale, dpr = call.args
        assert identity == ("idle", ix, "full") and (scale, dpr) == (125, 1.75)
        assert call.kwargs == {"cap_to_native": True, "idle_lookahead": True}
        render()
        catalog.rendered_frame.assert_called_with("idle", ix, "full")


def _scaled_display(rect=(0, 0, 672, 868)):
    display = object.__new__(dcomp.DCompPresenter)
    display._ctx = C.c_void_p(801)
    display._adapter = display._dcomp_dev = None
    display._last_rect = rect
    display._create_swapchain_for_size = Mock(side_effect=[C.c_void_p(i) for i in range(200, 300)])
    display._get_backbuffer = Mock(return_value=C.c_void_p(400))
    display._upload_to_swapchain = Mock()
    display._dxgi = Mock(return_value=0)
    return display


def _scaled_atlas(source):
    display = _scaled_display()
    atlas = display._new_playback_sheet(replace(source, video=None))
    image = QImage(*atlas.size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    for index in range(atlas.spec.frame_count):
        atlas.capture_scaled(display, index, image)
    assert atlas.complete
    return atlas


def test_scaled_images_draw_and_hold_each_cell_at_the_same_origin(sheet, monkeypatch):
    _, frame, calls, released = sheet
    pose = replace(frame, video=None, size=(576, 744))
    display = _scaled_display((0, 0, *pose.size))
    ordinary = display._new_playback_sheet(pose)
    assert display._fits_view(ordinary, pose)
    display._last_rect = (0, 0, 672, 868)
    assert not display._fits_view(ordinary, pose)
    ordinary.close()

    atlas = display._new_playback_sheet(pose)
    assert atlas.reserved == pose.spec.frame_count * 2 * (3 * 3 * 256**2 * 5)
    assert display._fits_view(atlas, pose) and sum(map(bool, atlas._cells)) == 1
    image = QImage(*pose.size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(1)
    copy = Mock()
    monkeypatch.setattr(idle, "com_call", copy)
    try:
        assert not atlas.write_cell(None, None, 3)
        assert not atlas.write_strip(None, image, 3)
        source = C.c_void_p(802)
        atlas.capture_scaled(display, 3, image, source)
        assert copy.call_args.args[:3] == (801, 46, None)
        assert copy.call_args.args[5:] == (0, 0, 0, 0, source, 0, None)
        assert 400 in released and atlas.captured == {3}
        display._create_swapchain_for_size.assert_called_with(*pose.size, buffers=2)
        display._dxgi.assert_called_once_with(atlas._cells[3], 8, (idle.UINT, idle.UINT), 0, 0)
        atlas.capture_scaled(display, 3, image)
        display._upload_to_swapchain.assert_not_called()
        atlas.capture_scaled(display, 0, image)
        display._upload_to_swapchain.assert_called_once_with(atlas.surface, image)
        assert set(atlas._alpha) == atlas.captured == {0, 3}
        visual = atlas._create_visual(None, None, hold=3)
        assert calls[-1][2] == "SetContent(hold)" and calls[-1][3][0] is atlas._cells[3]
        assert not any(label == "SetOffset(hold)" for _, _, label, _ in calls)
        idle.release(visual)
    finally:
        atlas.close()
        atlas.close()
    assert released.count(200) == released.count(201) == 1
    assert atlas not in idle._reservations and not atlas.surface


@pytest.mark.parametrize("retime", [False, True])
def test_scaled_images_have_one_visible_layer_at_each_authored_boundary(sheet, monkeypatch, retime):
    _, source, calls, _ = sheet
    pose = replace(source, video=None)
    atlas = _scaled_atlas(pose)
    monkeypatch.setattr(idle.IdleClock, "begin_ticks", lambda *a, **kw: 123)
    rate = idle._RateChange(3, (0, 17_000_000, 33_000_000)) if retime else None
    durations = pose.spec.durations
    expected = tuple(rate.steps(pose.spec, pose.clock)) if rate else tuple(
        (sum(durations[:i]) / 1000, i) for i in range(pose.spec.frame_count)
    )
    animation = idle._animation
    keys = []

    def record(device, steps, period, begin, **options):
        track = list(steps)
        keys.append(track)
        assert begin == 123 and period == pose.spec.cycle_ms / 1000
        assert options["lead"] == (.033 if retime else 0.)
        return animation(device, iter(track), period, begin, **options)

    monkeypatch.setattr(idle, "_animation", record)
    try:
        visual = atlas._create_visual(None, pose.clock, rate=rate)
        idle.release(visual)
        assert len(keys) == pose.spec.frame_count
        assert [args[0] for _, _, label, args in calls if label == "SetContent(cell)"] == atlas._cells
        for at, index in expected:
            offsets = [next(v for t, v in reversed(track) if t <= at) for track in keys]
            assert offsets == [0 if i == index else atlas.size[0] + 2 for i in range(len(keys))]
    finally:
        atlas.close()


def test_scaled_loop_decline_and_failed_upload_leave_other_caches_intact(sheet, monkeypatch):
    other, source, _, released = sheet
    display = _scaled_display()
    display._motion_sheets.append(other)
    pose = replace(source, video=None)
    reserve = Mock(return_value=False)
    monkeypatch.setattr(idle, "_can_reserve", reserve)
    assert not display._new_playback_sheet(replace(_pose(count=129), video=None)).surface
    reserve.assert_not_called()
    assert not display._new_playback_sheet(pose).surface
    reserve.assert_called_once()
    display._create_swapchain_for_size.assert_not_called()
    reserve.return_value = True
    atlas = display._new_playback_sheet(pose)
    image = QImage(*pose.size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    display._dxgi.return_value = -1
    with pytest.raises(OSError, match="Present"):
        atlas.capture_scaled(display, 1, image)
    assert not atlas.captured and not atlas._alpha
    display._create_swapchain_for_size.side_effect = OSError("device lost")
    with pytest.raises(OSError, match="device lost"):
        atlas.capture_scaled(display, 2, image)
    atlas.close()
    assert released == [201, 200] and set(idle._reservations) == {other}
    assert display._motion_sheets == [other] and other.surface


def test_cell_animation_failure_releases_children_without_publishing(sheet, monkeypatch):
    _, source, calls, released = sheet
    pose = replace(source, video=None)
    atlas = _scaled_atlas(pose)
    cells = [p.value for p in atlas._cells]
    original = idle._call

    def fail(ptr, slot, name, *args):
        if name == "AddVisual(cell)" and calls and any(c[2] == name for c in calls):
            raise OSError("attach")
        original(ptr, slot, name, *args)

    monkeypatch.setattr(idle, "_call", fail)
    try:
        with pytest.raises(OSError, match="attach"):
            atlas._create_visual(None, pose.clock)
        assert not atlas.visual
        # Parent, two children and their animations have been released.
        assert len(released) == 5 and set(cells).isdisjoint(released)
        assert not any(c[2].startswith("Commit") for c in calls)
    finally:
        atlas.close()


@pytest.mark.parametrize("stop", ["complete", "closing", "expired", "replace", "retire", "error"])
def test_scaled_warmup_limits_one_cell_per_turn_and_stops_with_its_owner(monkeypatch, stop):
    from shiyi_desktop_pet import pet_window

    now = [10.]
    monkeypatch.setattr(pet_window, "monotonic", lambda: now[0])
    calls = []
    callbacks = []
    timer = SimpleNamespace(singleShot=lambda ms, owner, fn: callbacks.append((ms, owner, fn)))
    monkeypatch.setattr(pet_window, "QTimer", timer)
    image = object()
    frame = SimpleNamespace(image=image, body_image=image, mirrored=False, canonical_x_flipped=False)
    other = SimpleNamespace(image=image, body_image=object(), mirrored=False, canonical_x_flipped=False)
    ready = {1: (frame, image, None), 2: (other, image, None), 4: (frame, image, None)}

    def capture(display, index, picture):
        assert display is actual and picture is image
        calls.append(index)
        if stop == "error":
            raise OSError("unavailable")
        atlas.captured.add(index)

    atlas = SimpleNamespace(
        captured={0}, complete=False, surface=True, retired=False, capture_scaled=capture,
    )
    actual = SimpleNamespace(_idle_atlas=atlas)
    win = SimpleNamespace(_closing=False, _dcomp=actual, _surface_cache=SimpleNamespace(cached_frame=ready.get))
    from functools import partial

    win._warm_scaled_strip = partial(PetWindow._warm_scaled_strip, win)
    timer.singleShot(0, win, partial(win._warm_scaled_strip, atlas, dict(enumerate(range(5))), now[0] + .8))

    def tick(expected_delay=0):
        assert len(callbacks) == 1
        ms, owner, run = callbacks.pop()
        assert ms == expected_delay and owner is win
        run()

    assert not calls
    tick()
    assert calls == [1]
    if stop == "closing":
        win._closing = True
    if stop == "expired":
        now[0] += .81
    if stop == "replace":
        actual._idle_atlas = object()
    if stop == "retire":
        atlas.retired = True
    if stop != "error":
        tick()
    if stop == "complete":
        assert calls == [1, 4]
        tick()
        assert calls == [1, 4]
        ready[3] = ready[1]
        tick(12)
        assert calls == [1, 4, 3]
    else:
        assert calls == [1]
    assert not callbacks


@pytest.mark.parametrize("hr", [0, -1])
def test_opening_batch_has_no_absolute_begin_or_repeat(sheet, monkeypatch, hr):
    _, _, calls, released = sheet
    native = Mock(return_value=hr)
    monkeypatch.setattr(idle, "_native_opening", native)
    plan = [(0., 1), (.017, 15), (.033, 55)]
    if hr < 0:
        with pytest.raises(OSError):
            idle._animation(None, iter(plan), .05, None, repeat=False)
        assert len(released) == 1
    else:
        track = idle._animation(None, iter(plan), .05, None, repeat=False)
        assert not released
        idle.release(track)
    assert not calls
    native.assert_called_once()
    ptr, period, count, times, offsets = native.call_args.args
    assert not ptr and period == .05 and count == 3
    assert list(zip(times, offsets, strict=True)) == plan


def test_scaled_read_ahead_cannot_upload_a_smaller_input_mask_as_pixels(sheet):
    _, source, _, _ = sheet
    mask = QImage(24, 30, QImage.Format.Format_ARGB32_Premultiplied)
    mask.fill(0)
    display = _scaled_display()
    atlas = display._new_playback_sheet(replace(source, video=None, hit_image=mask))
    try:
        with pytest.raises(ValueError, match="backbuffer"):
            atlas.capture_scaled(display, 0, mask)
        assert not atlas.captured and not atlas._alpha
        display._upload_to_swapchain.assert_not_called()
    finally:
        atlas.close()


def test_unchanged_clock_does_no_com_work_and_mask_tracks_the_displayed_pose(sheet, monkeypatch):
    atlas, pose, calls, _ = sheet
    atlas.captured.update(range(pose.spec.frame_count))
    assert atlas.complete and atlas.matches(pose)
    assert not atlas.matches(replace(pose, first=0))
    assert not atlas.matches(replace(pose, video=object()))
    assert not atlas.matches(replace(pose, spec=replace(pose.spec)))
    assert not atlas.matches(replace(pose, size=(80, 90)))
    atlas.play(None, None, None, pose)
    assert atlas.active
    times = [args[0] for _, _, op, args in calls if op == "AddCubic"]
    assert set(times) == {0, .017, .034, .050, .067}
    assert [args for _, _, op, args in calls if op == "AddRepeat"] == [(.083, .083)] * 2
    calls.clear()
    new = replace(pose, mask=object())
    atlas.play(None, None, None, new)
    assert calls == []
    monkeypatch.setattr(idle, "perf_counter_ns", lambda: 99_999_999)
    assert atlas.hit_cell(pose.mask, 9) == 9
    assert atlas.hit_cell(new.mask, 9) == 107
    monkeypatch.setattr(idle, "perf_counter_ns", lambda: 100_000_000)
    assert atlas.hit_cell(new.mask, 9) == 108
    atlas.retire(None, None, None)
    monkeypatch.setattr(idle, "perf_counter_ns", lambda: 149_000_000)
    assert atlas.hit_cell(new.mask, 9) == 108
    assert not atlas.matches(new)
    atlas.detach(None, None)
    assert not atlas.active and atlas.hit_cell(new.mask, 9) == 9


def test_idle_return_holds_the_first_cell_and_its_mask_until_the_clock_starts(sheet, monkeypatch):
    atlas, pose, calls, _ = sheet
    atlas.captured.update(range(pose.spec.frame_count))
    atlas.play(None, None, None, pose)
    atlas.detach(None, None)
    assert atlas.mask is pose.mask and atlas.hit_cell(pose.mask, 11) == 11
    frame = SimpleNamespace(identity=("pet", "idle", "full", 0, ""), canonical_x_flipped=False)
    opening = replace(pose, frame=frame, clock=None)
    calls.clear()
    atlas.play(None, None, None, opening)
    assert atlas.active and atlas.clock is None
    assert [args[0] for _, _, op, args in calls if op == "SetOffset(hold)"] == [-1, -1]
    assert not any(op == "AddRepeat" for _, _, op, _ in calls)
    calls.clear()
    atlas.play(None, None, None, opening)
    assert not calls
    monkeypatch.setattr(idle, "perf_counter_ns", lambda: 100_000_000)
    assert atlas.hit_cell(pose.mask, 11) == pose.first
    atlas.play(None, None, None, pose)
    assert atlas.hit_cell(pose.mask, 11) == pose.first + 1
    atlas.close()
    assert atlas.mask is None


def test_fractional_repeat_renews_against_the_original_epoch_without_a_new_upload(sheet, monkeypatch):
    atlas, pose, calls, released = sheet
    now = 170_000_000
    monkeypatch.setattr(idle, "perf_counter_ns", lambda: now)
    atlas.captured.update(range(pose.spec.frame_count))
    atlas.play(None, None, None, pose)
    original_visual = atlas.visual.value
    surface = atlas.surface.value
    calls.clear()
    now += 165_999_999
    atlas.play(None, None, None, pose)
    assert calls == []
    now += 1
    atlas.play(None, None, None, pose)
    assert atlas.clock is pose.clock and atlas.complete and atlas.surface.value == surface
    assert original_visual in released and atlas.visual.value != original_visual
    assert [args for _, _, name, args in calls if name == "SetAbsoluteBeginTime"] == [(1234,), (1234,)]
    assert [name for _, _, name, _ in calls if name.startswith("Commit")] == ["Commit(idle)"]
    assert all(name != "BeginDraw" for _, _, name, _ in calls)


@pytest.mark.parametrize(("stretch", "cycles"), [(1., 5), (1.25, 4), (.75, 2)])
def test_repeated_track_uses_one_copy_of_each_cell_and_renews(sheet, monkeypatch, stretch, cycles):
    atlas, pose, calls, _ = sheet
    submitted = []

    def submit(_, begin, period, count, times, offsets, copies):
        submitted.append((period, count, tuple(times), tuple(offsets), copies))
        return 0

    assert idle._repeat_group(3.067 * stretch, 184) == 1
    monkeypatch.setattr(idle, "_native_repeat", submit)
    monkeypatch.setattr(idle, "perf_counter_ns", lambda: 0)
    assert idle._repeat_group(6., 360) == 1
    durations = (16, 17, 17) * 61 + (17,)
    atlas.spec = AnimationSpec(0, len(durations), 17, None, frame_durations=durations)
    atlas.captured.update(range(len(durations)))
    clock = replace(pose.clock, stretch=stretch)
    atlas.play(None, None, None, replace(pose, spec=atlas.spec, clock=clock))
    assert len(submitted) == 2
    for axis, (period, count, times, offsets, copies) in enumerate(submitted):
        assert period == 3067 * stretch / 1000
        assert count == 184 and copies == cycles
        assert times == tuple(sum(durations[:i]) * stretch / 1000 for i in range(count))
        assert offsets == tuple(atlas._offset(i)[axis] for i in range(count))
    assert 2 * 3067 * stretch * 1e6 < atlas._refresh_ns < 90e9
    assert not any(name == "BeginDraw" for _, _, name, _ in calls)


def test_exact_repeat_can_run_indefinitely_without_track_renewal(sheet, monkeypatch):
    atlas, pose, calls, _ = sheet
    atlas.spec = AnimationSpec(0, 5, 1000, None)
    pose = replace(pose, spec=atlas.spec)
    atlas.play(None, None, None, pose)
    calls.clear()
    monkeypatch.setattr(idle, "perf_counter_ns", lambda: 86_400_000_000_000)
    atlas.play(None, None, None, pose)
    assert calls == []


@pytest.mark.parametrize("running", [False, True])
def test_rejected_composition_restores_previous_content(sheet, monkeypatch, running):
    atlas, pose, calls, released = sheet
    atlas.captured.update(range(pose.spec.frame_count))
    if running:
        atlas.play(None, None, None, pose)
    old = atlas.visual.value
    prior = idle._call

    def fail(ptr, slot, label, *args):
        if label == "Commit(idle)":
            raise OSError("rejected")
        prior(ptr, slot, label, *args)

    monkeypatch.setattr(idle, "_call", fail)
    with pytest.raises(OSError, match="rejected"):
        atlas.play(None, None, None, replace(pose, clock=replace(pose.clock, stretch=.75)))
    assert atlas.visual.value == old and old not in released
    assert [op for _, _, op, _ in calls[-3:]] == [
        "RemoveVisual(cancel)", "AddVisual(restore)" if running else "SetContent(restore)", "Commit(restore)",
    ]
    assert len(released) == (5 if running else 3)


@pytest.mark.parametrize("fail", [False, True])
def test_native_tile_copy_publishes_only_on_success(sheet, monkeypatch, fail):
    atlas, _, calls, _ = sheet
    rects = []

    def native(context, buffer, surface, rect):
        assert (context, buffer, surface) == (17, 18, atlas.surface)
        area = rect._obj
        rects.append((area.left, area.top, area.right, area.bottom))
        return -1 if fail else 0

    monkeypatch.setattr(idle, "_native_copy", native)
    if fail:
        with pytest.raises(OSError, match="CopyCell"):
            atlas.capture(17, 18, 3)
        assert not atlas.captured and not atlas.pending
    else:
        atlas.capture(17, 18, 3)
        assert atlas.captured == {3} and atlas.pending == 1
    x, y = atlas._offset(3)
    assert rects == [(x, y, x + atlas.size[0], y + atlas.size[1])]
    assert calls == []


@pytest.mark.parametrize("first_live", [False, True])
def test_failed_copy_ends_draw_and_does_not_publish_a_hole(sheet, monkeypatch, first_live):
    atlas, _, calls, released = sheet
    original = idle._call

    def draw(ptr, slot, label, *args):
        if label == "BeginDraw":
            args[-2]._obj.value = 30
            args[-1]._obj.x, args[-1]._obj.y = 7, 13
        original(ptr, slot, label, *args)

    def copy(ctx, slot, restype, types, dest, subresource, x, y, *args):
        assert (slot, dest.value, x, y) == (46, 31, 7, 13)
        raise OSError("copy failed")

    monkeypatch.setattr(idle, "_call", draw)
    monkeypatch.setattr(idle, "query_interface", lambda *args: C.c_void_p(31))
    monkeypatch.setattr(idle, "com_call", copy)
    with pytest.raises(OSError, match="copy failed"):
        if first_live:
            atlas.snapshot(None, None, None)
        else:
            atlas.capture(None, None, 3)
    assert not atlas.captured and atlas.pending == 0
    assert released == ([31, 30, 2] if first_live else [31, 30])
    assert [op for _, _, op, _ in calls] == ["BeginDraw", "EndDraw"]


@pytest.mark.parametrize("failure", [None, "backbuffer", "copy", "present"])
def test_scaled_snapshot_uses_an_independent_chain_without_touching_the_loop(sheet, monkeypatch, failure):
    _, source, _, released = sheet
    display = _scaled_display()
    atlas = _scaled_atlas(source)
    atlas.visual = C.c_void_p(88)
    chain = C.c_void_p(700)
    display._create_swapchain_for_size.side_effect = [chain]
    copy = Mock()
    monkeypatch.setattr(idle, "com_call", copy)
    if failure == "backbuffer":
        display._get_backbuffer.side_effect = OSError("backbuffer")
    if failure == "copy":
        copy.side_effect = OSError("copy")
    if failure == "present":
        display._dxgi.return_value = -1
    try:
        prior = tuple(cell.value for cell in atlas._cells)
        buffer = C.c_void_p(802)
        if failure:
            with pytest.raises(OSError):
                atlas.scaled_snapshot(display, buffer)
            assert 700 in released
        else:
            assert atlas.scaled_snapshot(display, buffer) is chain
            assert 700 not in released
            assert copy.call_args.args[5:] == (0, 0, 0, 0, buffer, 0, None)
            display._dxgi.assert_called_once_with(chain, 8, (idle.UINT, idle.UINT), 0, 0)
            idle.release(chain)
        assert (400 in released) == (failure != "backbuffer")
        display._create_swapchain_for_size.assert_called_once_with(*atlas.size, buffers=2)
        assert tuple(cell.value for cell in atlas._cells) == prior
        assert atlas.complete and atlas.active
    finally:
        atlas.close()


@pytest.mark.parametrize("scaled", [False, True])
@pytest.mark.parametrize("failed_present", [False, True])
def test_first_live_frame_replaces_the_loop_in_one_commit(sheet, monkeypatch, failed_present, scaled):
    atlas, source, _, _ = sheet
    if scaled:
        atlas = _scaled_atlas(source)
    atlas.visual = C.c_void_p(88)
    p = object.__new__(dcomp.DCompPresenter)
    p._idle_atlas, p._sc_size = atlas, atlas.size
    p._swapchain = C.c_void_p(21)
    p._dcomp_dev, p._dcomp_visual, p._ctx = None, None, None
    events = []

    def submit(ptr, slot, *args):
        if slot == 8:
            events.append("present")
            return -1 if failed_present else 0
        assert slot == 15
        events.append(("content", args[-1].value))
        return 0

    def attach(ptr, slot, name, *args):
        events.append(("content", args[-1].value) if slot == 15 else "detach")

    def copy(device, context, buffer):
        events.append(("copy", buffer.value))
        return C.c_void_p(23)

    monkeypatch.setattr(p, "_get_backbuffer", lambda chain: C.c_void_p(22))
    monkeypatch.setattr(p, "_commit", lambda: events.append("commit") or 0)
    if scaled:
        monkeypatch.setattr(atlas, "snapshot", Mock(side_effect=AssertionError("sampling changed")))
        monkeypatch.setattr(atlas, "scaled_snapshot", lambda display, buffer: copy(display, None, buffer))
    else:
        monkeypatch.setattr(atlas, "snapshot", copy)
    monkeypatch.setattr(dcomp, "wintypes", idle.wintypes, raising=False)
    monkeypatch.setattr(dcomp, "_com_call", submit)
    monkeypatch.setattr(dcomp, "_com_release", lambda ptr: events.append(("release", ptr.value)), raising=False)
    monkeypatch.setattr(dcomp, "_check_hr", idle.check_hr, raising=False)
    monkeypatch.setattr(idle, "_call", attach)
    status = p._present_swapchain(False)
    assert events[:3] == [("copy", 22), ("release", 22), "present"]
    if failed_present:
        assert status < 0 and atlas.active and events[3:] == [("release", 23)]
        atlas.close()
        return
    assert status == 0 and not atlas.active
    # The swap chain's old contents cannot be exposed while Present is still in flight.
    assert events[3:] == [("content", 23), "detach", "commit", ("release", 23)]
    events.clear()
    assert p._present_swapchain(False) == p._present_swapchain(False) == 0
    assert events == ["present", ("content", 21), "commit", "present"]
    atlas.close()


def test_cache_only_failure_keeps_the_successful_live_presentation(sheet, monkeypatch):
    atlas, _, _, _ = sheet
    presenter = object.__new__(dcomp.DCompPresenter)
    presenter._idle_atlas = atlas
    presenter._dcomp_dev = None
    atlas.pending = 4

    def failed(*args):
        raise OSError("offscreen flush failed")

    monkeypatch.setattr(dcomp, "_com_call", failed)
    monkeypatch.setattr(dcomp, "_check_hr", idle.check_hr, raising=False)
    presenter._finish_swapchain(False)
    assert presenter._idle_atlas is None and presenter._idle_retry_after > 0
    with pytest.raises(OSError, match="flush"):
        presenter._finish_swapchain(True)


def test_commit_draw_and_release_share_one_transaction_lock(sheet, monkeypatch):
    atlas, _, _, _ = sheet
    presenter = object.__new__(dcomp.DCompPresenter)
    presenter._dcomp_dev = None
    # Substitute a lock exposing locked() even on Python 3.12.
    atlas._draw_lock = presenter._draw_lock = Lock()
    calls = []

    def locked(phase):
        assert presenter._draw_lock.locked()
        calls.append(phase)
        return 0

    monkeypatch.setattr(atlas, "_draw", lambda *args: locked("copy"))
    monkeypatch.setattr(dcomp, "_com_call", lambda obj, slot, *args: locked("commit" if slot == 3 else slot))
    release = idle.release

    def release_surface(ptr):
        if ptr is atlas.surface and ptr:
            locked("release")
        release(ptr)

    monkeypatch.setattr(idle, "release", release_surface)
    assert atlas.write_cell(None, None, 0)
    assert presenter._commit() == 0
    assert presenter._dxgi(None, 8, ()) == 0
    atlas.close()
    assert not atlas.write_cell(None, None, 1)
    assert calls == ["copy", "commit", 8, "release"]


def test_failed_present_releases_the_draw_lock(monkeypatch):
    presenter = object.__new__(dcomp.DCompPresenter)
    presenter._draw_lock = Lock()
    presenter._swapchain = C.c_void_p(1)

    def fault(chain, slot, result, types, *values):
        assert chain is presenter._swapchain and slot == 8 and values == (0, 0)
        assert presenter._draw_lock.locked()
        raise OSError("busy device")

    monkeypatch.setattr(dcomp, "_com_call", fault)
    with pytest.raises(OSError, match="busy device"):
        presenter._present_swapchain(False)
    assert not presenter._draw_lock.locked()


def test_background_prefix_becomes_visible_only_when_complete(sheet, monkeypatch):
    atlas, pose, _, _ = sheet
    presenter = object.__new__(dcomp.DCompPresenter)
    presenter._idle_atlas = atlas
    presenter._ctx = None
    running = True
    atlas.primer = SimpleNamespace(is_alive=lambda: running, publish=lambda target: target.captured.update((0, 1)))
    drawn = []
    monkeypatch.setattr(atlas, "_draw", lambda ctx, buf, i: drawn.append(i))
    presenter._capture_idle(pose, None)
    assert not drawn and not atlas.captured and not atlas.complete
    running = False
    presenter._capture_idle(pose, None)
    assert atlas.primer is None and drawn == [2] and atlas.captured == {0, 1, 2}
    assert not atlas.complete
    for i in (4, 3):
        presenter._capture_idle(replace(pose, frame=SimpleNamespace(
            identity=("pet", "idle", "full", i, ""), canonical_x_flipped=False,
        )), None)
    assert drawn == [2, 4, 3] and atlas.complete


def test_webp_loop_never_replaces_a_pending_video_or_a_remapped_strip():
    pose = _pose(count=30)
    image = QImage(*pose.size, QImage.Format.Format_ARGB32_Premultiplied)
    frame = pose.frame
    frame.mirrored = False
    frame.image = frame.body_image = image
    layer = SimpleNamespace(frame_map=None)
    definition = SimpleNamespace(spec=pose.spec, role=ActionRole.IDLE, layers=(layer,))
    window = SimpleNamespace(
        _closing=False, _scale_preview=False, _video=None, _is_media_blocked=lambda: False,
        _video_decode_mode="auto", _dcomp=SimpleNamespace(can_play_idle=lambda _: False),
        _prime_idle_strip=None,
        _catalog=SimpleNamespace(definition=lambda _: definition, video_cell=lambda *_: (pose.video, 2)),
    )

    def prepare():
        PetWindow.prepare_idle_strip(window, frame, image, pose.clock)
        return window._idle_pose

    assert prepare() is None
    window._video_decode_mode = "webp_only"
    assert prepare().frame is frame
    window._video = object()
    assert prepare() is None
    window._video = None
    window._video_decode_mode = "auto"
    window._catalog.video_cell = lambda *_: None
    assert prepare().video is None
    layer.frame_map = (0, 1, 0)
    assert prepare() is None
    layer.frame_map = None
    definition.role = ActionRole.INTERACTION
    assert prepare() is None
    definition.role = ActionRole.IDLE
    frame.mirrored = True
    assert prepare() is None


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("rate", [42, 110, 180])
def test_simple_idle_uses_authored_exposure_and_exact_input_resolution(sheet, monkeypatch, native, rate):
    from PySide6.QtCore import QPoint, QPointF, QRect, QRectF
    from shiyi_desktop_pet.models import RenderedFrame

    _, source, _, _ = sheet
    count = 7 if rate == 180 else 28 if rate == 110 else 73
    spec = AnimationSpec(0, count, rate, None)
    front = QImage(21, 11, QImage.Format.Format_ARGB32_Premultiplied)
    front.fill(0)
    image = QImage(12, 6, front.format()) if native else front
    image.fill(0)
    image.setPixel(2, 3, 0x01000000)
    frame = RenderedFrame(
        image=image, body_image=image, body_rect=QRect(0, 0, 12, 6), anchor=QPoint(6, 6),
        identity=("pet", "idle", "full", 0, (("main", 0),)),
    )
    definition = SimpleNamespace(spec=spec, role=ActionRole.IDLE, layers=(SimpleNamespace(frame_map=None),))
    presenter = Mock(active=True)
    presenter.stage_idle_decoder.return_value = False
    presenter.present.return_value = True
    window = SimpleNamespace(
        _dcomp=presenter, _closing=False, _scale_preview=False, _video=None, _video_hit=None,
        _presented_video_hit=None, _current_frame=frame, _scaled_image=front, _is_media_blocked=lambda: False,
        _video_decode_mode="auto", _catalog=SimpleNamespace(
            definition=lambda _: definition, video_cell=lambda *_: None, has_video=False),
        _prime_idle_strip=Mock(), _force_next_repaint=False, _dcomp_presented_key=None,
        _dcomp_frame_key=lambda: None, _finish_frame_presentation=Mock(), isVisible=lambda: True,
        _actor_footprint=False, _dcomp_phys_offset=QPoint(), _scaled_body_rect=QRectF(0, 0, 12, 6),
        _image_body_rect=QRectF(0, 0, 12, 6),
    )
    assert not PetWindow.prepare_idle_strip(window, frame, image, source.clock, native=native)
    PetWindow._present_current_frame(window, dcomp_checked=True)
    pose = presenter.present.call_args.kwargs["idle_pose"]
    assert pose.frame.image is front and pose.size == (21, 11) and pose.spec is spec
    assert pose.hit_image is (image if native else None)
    assert pose.prime is (None if native else window._prime_idle_strip)
    assert window._current_frame is frame and window._current_frame.image is image
    display = object.__new__(dcomp.DCompPresenter)
    display._last_rect = (0, 0, *pose.size)
    display._idle_atlas = presenter._idle_atlas = atlas = idle.IdleAtlas(pose, None, None)
    display._multithread = False
    display._ctx = None
    monkeypatch.setattr(atlas, "_draw", lambda *args: None)
    try:
        display._capture_idle(pose, None)
        assert atlas.captured == {0}
        assert atlas._alpha[0].size() == image.size()
        assert atlas._alpha[0].pixelIndex(2, 3) == 1
        assert atlas._alpha[0].pixelIndex(3, 3) == 0
        if native:
            with pytest.raises(ValueError):
                atlas.alpha_mask(front)
        atlas.visual = C.c_void_p(600)
        atlas._held = 0
        x = 2.5 * 12 / image.width()
        y = 3.5 * 6 / image.height()
        image.fill(0)
        assert PetWindow._body_display_pixel(window, QPointF(x, y)) == (2, 3)
        assert PetWindow._body_display_pixel(window, QPointF(0, 0)) is None
    finally:
        atlas.close()


@pytest.mark.parametrize("scaled_webp", [False, True])
def test_native_loop_ownership_and_live_frame_handoff(qtbot, monkeypatch, scaled_webp):
    if sys.platform != "win32" or QGuiApplication.platformName() != "windows":
        pytest.skip("Windows GUI DirectComposition test")
    host = QWidget()
    qtbot.addWidget(host)
    host.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool)
    host.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    host.setGeometry(20, 20, 60, 60)
    host.show()
    presenter = dcomp.DCompPresenter(int(host.winId()))
    try:
        if not presenter.video_support_enabled:
            pytest.skip("No Direct3D video device")
        monkeypatch.setattr(idle, "_can_reserve", lambda *args: True)
        size = presenter._pet_physical_rect()[2:]
        pose = _pose(size=size)
        pose = replace(pose, clock=replace(pose.clock, sampled_ns=perf_counter_ns()))
        image = QImage(*size, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0)
        assert presenter.present(image)
        atlas = idle.IdleAtlas(pose, presenter._dcomp_dev, presenter._adapter)
        presenter._idle_atlas = atlas
        for index in (3, 2, 4, 0, 2, 1):
            assert not presenter.can_play_idle(pose)
            image.fill(0xFF000000 | index)
            presenter._upload_to_swapchain(presenter._swapchain, image)
            buffer = presenter._get_backbuffer(presenter._swapchain)
            try:
                atlas.capture(presenter._ctx, buffer, index)
            finally:
                idle.release(buffer)
            presenter._finish_swapchain(False)
        assert atlas.complete and presenter.play_idle(pose)
        assert not presenter.can_play_idle(replace(pose, first=0))
        presenter.invalidate_geometry()
        assert not presenter.can_play_idle(pose)
        presenter.sync_geometry()
        assert presenter.play_idle(replace(pose, clock=replace(pose.clock, stretch=1.25)))
        assert presenter.present(image, mirrored=True)
        assert presenter._showing_snapshot and not atlas.active and not presenter.can_play_idle(pose)
        assert presenter.present(image) and not presenter._showing_snapshot
        assert presenter.play_idle(pose)
        presenter.retire_idle()
        assert atlas.active and atlas.retired and atlas.clock is None
        assert not presenter.can_play_idle(pose)
        assert presenter.present(image)
        assert presenter._idle_atlas is None and not atlas.surface and presenter._showing_snapshot

        # No video hitmask exists for a WebP-only pack. Keep the same >0
        # threshold and index the captured mask for the compositor's phase.
        if scaled_webp:
            size = size[0] - 7, size[1] - 5
        pose = replace(pose, video=None, mask=None, first=0, size=size)
        for index in range(pose.spec.frame_count):
            image = QImage(*size, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(0)
            image.setPixelColor(index, 4, QColor(10, 40, 30, 1))
            frame = SimpleNamespace(
                identity=("pet", "idle", "full", index, ""), image=image, canonical_x_flipped=False,
            )
            pose = replace(pose, frame=frame)
            assert presenter.present(image, idle_pose=pose)
        assert presenter.present(image, idle_pose=pose)
        atlas = presenter._idle_atlas
        assert atlas.active and not presenter.video_active
        assert atlas.uses_scaled_cells is scaled_webp
        monkeypatch.setattr(idle, "perf_counter_ns", lambda: pose.clock.start_ns + 34_000_000)
        mask = atlas.strip_mask(pose.frame)
        assert [mask.pixelIndex(n, 4) for n in range(5)] == [0, 0, 1, 0, 0]
        presenter.hide()
        assert not atlas.surface and not atlas.active and not atlas._alpha
    finally:
        presenter.close()
        host.close()


@pytest.mark.parametrize("route", ["native", "compat", "failure", "invalid"])
def test_draw_guard_owns_only_the_validated_submission(monkeypatch, route):
    from shiyi_desktop_pet import _video_shader as vs

    shader = object.__new__(vs._VideoShader)
    for i, name in enumerate(("_device", "_context", "_texture", "_params", "_vs", "_ps", "_sampler",
                              "_luma", "_chroma"), 1):
        setattr(shader, name, C.c_void_p(i))
    guard, source, target = (C.c_void_p(i) for i in (21, 22, 23))
    events = []

    def validate(texture, device, out):
        assert texture is source and device is shader._device
        desc = out._obj
        desc.format, desc.sample.Count = vs._DXGI_FORMAT_P010, 1
        desc.mip_levels, desc.array_size, desc.width, desc.height = 1, 2, 64, 72
        events.append("validate")
        return True

    def guarded(*args):
        assert args[:7] == (guard, shader._context, source, 1, target, shader._texture, shader._params)
        assert args[7]._obj.opacity == pytest.approx(.75)
        assert args[8:] == (shader._vs, shader._ps, shader._sampler, shader._luma, shader._chroma, 32, 18)
        events.append("native")

    def fallback(*args):
        assert args[:3] == (source, 1, target)
        events.append("compat")
        if route == "failure":
            raise OSError("draw failed")

    monkeypatch.setattr(vs, "_native_desc", validate)
    monkeypatch.setattr(vs, "_native_guarded_draw", guarded if route in {"native", "invalid"} else None)
    monkeypatch.setattr(vs, "_com_call", lambda ptr, slot, *args: events.append((ptr, slot)))
    shader._ensure_texture = lambda *args: events.append("texture")
    shader._render_target = lambda dest: dest
    shader._draw = fallback

    def render():
        shader.render(
            source, 5 if route == "invalid" else 1, target, (64, 36), (32, 18),
            is_p010=True, full_range=False, mirror=True, alpha_floor=.01, opacity=.75, guard=guard,
        )

    if route == "invalid":
        with pytest.raises(ValueError, match="subresource"):
            render()
        assert events == ["validate"]
        return
    if route == "failure":
        with pytest.raises(OSError, match="draw failed"):
            render()
    else:
        render()
    expected = ["native"] if route == "native" else [(guard, 3), "compat", (guard, 4)]
    assert events == ["validate", "texture", *expected]


def _clip_setup(sheet, monkeypatch, *, length=160):
    _, pose, calls, _ = sheet
    monkeypatch.setattr(idle, "_native_clip", None)
    monkeypatch.setattr(idle.IdleClock, "begin_ticks", lambda self, period, *, repeat=True: 1234)
    clip = replace(pose, spec=AnimationSpec(0, length, 17, 1), frame=SimpleNamespace(
        identity=("pet", "act", "full", 2, ""), canonical_x_flipped=False,
    ))
    return clip, calls


def _at(clip, index):
    return replace(clip, frame=SimpleNamespace(
        identity=("pet", "act", "full", index, ""), canonical_x_flipped=False,
    ))


@pytest.mark.parametrize("stretch", [0.75, 1.0, 1.25])
def test_finite_action_stops_on_the_last_exact_cell_not_the_next_row(sheet, monkeypatch, stretch):
    clip, calls = _clip_setup(sheet, monkeypatch)
    clip = replace(clip, clock=replace(clip.clock, stretch=stretch))
    atlas = idle.IdleAtlas(clip, None, None)
    try:
        atlas.captured.update(range(clip.spec.frame_count))
        assert atlas.can_play(clip) and not atlas.can_play(replace(clip, clock=None))
        atlas.play(None, None, None, clip)
        assert atlas.through == clip.spec.frame_count
        assert not any(op == "AddRepeat" for _, _, op, args in calls)
        finish = [args for _, _, op, args in calls if op == "End"]
        assert len(finish) == 2
        end = clip.spec.cycle_ms * stretch / 1000
        assert finish == [(end, -value) for value in atlas._offset(159)]
        monkeypatch.setattr(idle, "perf_counter_ns", lambda: round((end + 1) * 1e9))
        assert atlas.hit_cell(clip.mask, -1) == clip.first + 159
        calls.clear()
        atlas.play(None, None, None, _at(clip, 159))
        assert not calls
    finally:
        atlas.close()


@pytest.mark.parametrize("finished", [True, False])
def test_partial_action_never_selects_an_unwritten_cell(sheet, monkeypatch, finished):
    clip, calls = _clip_setup(sheet, monkeypatch)
    atlas = idle.IdleAtlas(clip, None, None)
    worker = SimpleNamespace(
        is_alive=lambda: not finished, written=21, cancel=lambda: None,
        publish=lambda target: target.captured.update(range(worker.written)),
    )
    atlas.primer = worker
    try:
        assert not atlas.can_play(clip)
        worker.written = 22
        assert atlas.can_play(clip)
        atlas.play(None, None, None, clip)
        assert atlas.through == 22
        assert [args for _, _, op, args in calls if op == "End"] == [
            (.374, -value) for value in atlas._offset(21)
        ]
        monkeypatch.setattr(idle, "perf_counter_ns", lambda: 1_000_000_000)
        assert atlas.hit_cell(clip.mask, -1) == clip.first + 21
        assert atlas.can_play(_at(clip, 21)) and not atlas.can_play(_at(clip, 22))
        assert (atlas.primer is None) is finished
        if not finished:
            old = atlas.visual.value
            worker.written = 85
            calls.clear()
            assert atlas.can_play(_at(clip, 14))
            atlas.play(None, None, None, _at(clip, 14))
            assert atlas.visual.value != old and atlas.through == 85
            assert atlas.hit_cell(clip.mask, -1) == clip.first + 58
            assert all(args[0] == 1234 for _, _, op, args in calls if op == "SetAbsoluteBeginTime")
    finally:
        atlas.close()


@pytest.mark.parametrize("success", [True, False])
def test_changing_sheets_retires_only_the_visual_replaced_by_the_commit(sheet, monkeypatch, success):
    previous, pose, calls, released = sheet
    clip, _ = _clip_setup(sheet, monkeypatch)
    previous.captured.update(range(pose.spec.frame_count))
    previous.play(None, None, None, pose)
    old = previous.visual.value
    atlas = idle.IdleAtlas(clip, None, None)
    atlas.captured.update(range(clip.spec.frame_count))
    prior = idle._call
    calls.clear()

    def install(ptr, slot, name, *args):
        if name == "Commit(idle)":
            assert previous.visual.value == old and old not in released
            if not success:
                raise OSError("rejected")
        prior(ptr, slot, name, *args)

    monkeypatch.setattr(idle, "_call", install)
    try:
        if success:
            atlas.play(None, None, None, clip, replacing=previous)
            assert atlas.active and not previous.active and old in released
            assert previous.mask is pose.mask and previous.complete
        else:
            with pytest.raises(OSError, match="rejected"):
                atlas.play(None, None, None, clip, replacing=previous)
            assert previous.visual.value == old and old not in released and not atlas.active
            assert [op for _, _, op, _ in calls[-3:]] == [
                "RemoveVisual(cancel)", "AddVisual(restore)", "Commit(restore)",
            ]
    finally:
        atlas.close()


@pytest.mark.parametrize("case", [
    "promote", "decline", "cancel", "low_memory", "busy", "failed_commit",
    "alternate", "alternate_decline", "alternate_full", "alternate_incomplete",
    "alternate_promote", "alternate_flush_error", "alternate_evicted", "alternate_rejected",
])
def test_click_prefetch_never_displaces_a_loop_or_releases_the_worker_before_commit(sheet, monkeypatch, case):
    loop, pose, calls, _ = sheet
    clip, _ = _clip_setup(sheet, monkeypatch)
    loop.captured.update(range(pose.spec.frame_count))
    loop.play(None, None, None, pose)
    display = object.__new__(dcomp.DCompPresenter)
    display._idle_atlas = loop
    display._visible = display._multithread = True
    display._closed = False
    display._sc_size = pose.size
    display._visual_hwnd = 1
    display._dcomp_dev = C.c_void_p(500)
    display._adapter = None
    display._draw_lock = Lock()
    worker = Mock(written=40)
    worker.is_alive.return_value = True
    prime = Mock(return_value=None if case in ("decline", "alternate_decline") else worker)
    if case.startswith("alternate"):
        alternate = idle.IdleAtlas(replace(pose, video=None, mask=None, first=0), None, None)
        alternate.captured.update(range(pose.spec.frame_count))
        alternate._alpha.update(dict.fromkeys(alternate.captured, object()))
        if case == "alternate_incomplete":
            alternate._alpha.pop(0)
        display._saved_idle = alternate
    if case in ("low_memory", "alternate_full"):
        monkeypatch.setattr(idle, "_can_reserve", lambda *args: False)
    if case == "busy":
        display._saved_idle = other = Mock(preview=None)
        other.alternate_for.return_value = False
    calls.clear()
    display.prime_preview(replace(clip, clock=None, prime=prime))
    cached = display._saved_idle
    assert loop.active and display._idle_atlas is loop and loop.mask is pose.mask
    assert not any(op.startswith(("Commit", "AddVisual", "RemoveVisual")) for _, _, op, _ in calls)
    if case == "busy":
        display.discard_preview()
        assert cached is display._saved_idle is other
        other.close.assert_not_called()
        prime.assert_not_called()
        return
    if case in ("alternate", "alternate_promote", "alternate_flush_error", "alternate_evicted", "alternate_rejected"):
        assert alternate.surface and cached.preview_return is alternate
        if case == "alternate_rejected":
            display.can_play_idle = lambda pose: True
            display._drain_retired_visuals = lambda: None
            display._idle_device_check = float("inf")
            display._dcomp_visual = display._swapchain = None
            cached.play = Mock(side_effect=OSError("promotion rejected"))
            try:
                assert not display.play_idle(clip)
                cached.play.assert_called_once()
                assert display._idle_atlas is loop and loop.active and loop.mask is pose.mask
                assert display._saved_idle is alternate and alternate.surface and not cached.surface
                worker.cancel.assert_called_once_with()
            finally:
                display._clear_saved()
            return
        if case == "alternate_evicted":
            display._clear_saved()
            assert not cached.surface and not alternate.surface and display._saved_idle is None
            return
        if case == "alternate_flush_error":
            display._commit = Mock(return_value=-1)
            display._commit_preview(cached)
            assert display._saved_idle is alternate and alternate.surface and not cached.surface
            display._clear_saved()
            return
    elif case.startswith("alternate"):
        assert cached is alternate and alternate.surface
        assert prime.call_count == int(case == "alternate_decline")
        display.discard_preview()
        assert display._saved_idle is alternate and alternate.surface
        display._clear_saved()
        assert len(idle._reservations) == 1
        return
    if case in ("low_memory", "decline"):
        assert cached is None and len(idle._reservations) == 1
        assert prime.call_count == int(case == "decline")
        return
    assert cached is prime.call_args.args[1] and cached.primer is worker and not cached.prime_pending
    gate = cached.preview
    assert not gate.is_set() and not cached.active
    assert not cached.can_play(replace(clip, clock=None)) and cached.can_play(clip)
    if case in ("promote", "alternate_promote"):
        try:
            cached.play(None, None, None, clip, replacing=loop)
            if case == "alternate_promote":
                assert not alternate.surface and cached.preview_return is None
            assert cached.active and gate.is_set() and cached.preview is None
            display.discard_preview()
            assert cached is display._saved_idle and cached.surface and not loop.active
            worker.cancel.assert_not_called()
        finally:
            cached.close()
        return
    if case == "failed_commit":
        original = idle._call

        def fail(ptr, slot, name, *args):
            if name == "Commit(idle)":
                assert not gate.is_set()
                raise OSError("late rejection")
            return original(ptr, slot, name, *args)

        monkeypatch.setattr(idle, "_call", fail)
        with pytest.raises(OSError, match="late rejection"):
            cached.play(None, None, None, clip, replacing=loop)
        assert loop.active and not cached.active and not gate.is_set()
    display.discard_preview()
    display.discard_preview()
    worker.cancel.assert_called_once_with()
    if case == "alternate":
        assert display._saved_idle is alternate and alternate.alternate_for(loop)
        assert cached.preview_return is None
        display._clear_saved()
    assert display._saved_idle is None and loop.active and not cached.surface


@pytest.mark.parametrize("problem", ["budget", "draw", "allocation"])
def test_declined_action_keeps_the_previous_idle_sheet_available(sheet, monkeypatch, problem):
    saved, pose, _, _ = sheet
    clip, _ = _clip_setup(sheet, monkeypatch)
    saved.captured.update(range(pose.spec.frame_count))
    saved.mask = pose.mask
    presenter = object.__new__(dcomp.DCompPresenter)
    presenter._idle_atlas = saved
    presenter._dcomp_dev = presenter._adapter = presenter._ctx = None
    presenter._multithread = False
    if problem == "budget":
        monkeypatch.setattr(idle, "_can_reserve", lambda *args: False)
    else:
        def fail(*a, **kw):
            raise OSError("cache allocation declined")
        if problem == "allocation":
            monkeypatch.setattr(idle, "_make", fail)
        else:
            monkeypatch.setattr(idle.IdleAtlas, "capture", fail)
    presenter._capture_idle(clip, None)
    assert presenter._idle_atlas is saved and presenter._saved_idle is None
    assert saved.complete and saved.mask is pose.mask and saved.surface and not saved.retired
    assert presenter._clip_retry_after > 0 and presenter._idle_retry_after == 0
    assert len(idle._reservations) == 1


@pytest.mark.parametrize("state", ["loop", "held", "foreign", "opening", "preview", "inactive", "hidden"])
def test_decoder_switch_keeps_only_a_matching_loop_until_the_next_draw(sheet, monkeypatch, state):
    atlas, pose, calls, _ = sheet
    atlas.captured.update(range(pose.spec.frame_count))
    if state != "inactive":
        atlas.play(None, None, None, replace(pose, clock=None) if state == "held" else pose)
    presenter = object.__new__(dcomp.DCompPresenter)
    presenter._idle_atlas = atlas
    presenter._dcomp_dev = presenter._dcomp_visual = presenter._swapchain = None
    log = []
    frame = pose.frame if state != "foreign" else SimpleNamespace(identity=("pet", "other", "full", 2, ""))
    window = SimpleNamespace(
        _video_decode_mode="auto", _enable_dcomp=True, _failed_video_assets=set(),
        _catalog=SimpleNamespace(has_video=True), isVisible=lambda: state != "hidden", _is_media_blocked=lambda: False,
        _current_frame=frame, _dcomp=presenter, _scale_preview=state == "preview", hardware_accelerated=True,
        _video_opening_target=object() if state == "opening" else None, isMinimized=lambda: False,
        _dcomp_frame_key=lambda: (1,), _dcomp_presented_key=(1,), _retained_loop=lambda: None,
        release_video=lambda **kw: log.append(("release", kw)),
        _present_current_frame=lambda: log.append("repaint"), video_frame_available=SimpleNamespace(emit=lambda: log.append("wake")),
    )
    calls.clear()
    PetWindow.set_video_decode_mode(window, "webp_only")
    assert log[0] == ("release", dict(keep_hit=state != "hidden", retire_idle=state != "loop"))
    assert ("repaint" in log) == (state not in ("loop", "hidden"))
    assert log[-1] == "wake" and not calls
    if state == "loop":
        assert atlas.active and atlas.retired and atlas.clock is pose.clock and not atlas.matches(pose)
        monkeypatch.setattr(idle, "perf_counter_ns", lambda: 54_000_000)
        assert atlas.hit_cell(pose.mask, 0) == pose.first + 3
        # Closing a pack while waiting for its successor must still pin the pose.
        presenter.retire_idle()
        assert atlas.active and atlas.clock is None and atlas.hit_cell(pose.mask, 0) == pose.first + 3
    else:
        assert not atlas.retired


def test_start_new_read_ahead_when_the_previous_worker_exits(sheet, monkeypatch):
    from threading import Condition

    from shiyi_desktop_pet import _idle_primer
    from shiyi_desktop_pet._video_playback import VideoPlayback

    atlas, pose, _, _ = sheet
    old = Mock()
    old.is_alive.return_value = True
    video = SimpleNamespace(_condition=Condition(), _closed=False, _mode="auto", video=pose.video,
                            _primer=old, _priming_movement=False, _device_ref=object(), _session=None)
    presenter = object.__new__(dcomp.DCompPresenter)
    presenter._idle_atlas, presenter._multithread, presenter._ctx = atlas, True, None
    presenter._idle_retry_after = 0
    incoming = Mock()
    incoming.is_alive.return_value = True
    make = Mock(return_value=incoming)
    monkeypatch.setattr(_idle_primer, "IdlePrimer", make)
    wire = Mock()
    monkeypatch.setattr(atlas, "capture", wire)
    pose = replace(pose, prime=lambda p, a: VideoPlayback.prime_idle(video, p, a))
    presenter._capture_idle(pose, None)
    assert atlas.prime_pending and atlas.primer is None
    make.assert_not_called()
    assert wire.call_count == 1
    old.is_alive.return_value = False
    presenter._capture_idle(pose, None)
    presenter._capture_idle(pose, None)
    make.assert_called_once()
    incoming.start.assert_called_once()
    assert not atlas.prime_pending and atlas.primer is incoming
    assert wire.call_count == 1
    incoming.is_alive.return_value = False
    presenter._capture_idle(pose, None)
    incoming.publish.assert_called_once_with(atlas)
    assert atlas.primer is None and wire.call_count == 2 and not atlas.prime_pending


def _walk_poses(pose):
    frame = SimpleNamespace(identity=("pet", "right", "full", 0, ""), canonical_x_flipped=False)
    right = replace(pose, frame=frame)
    left = replace(right, frame=SimpleNamespace(
        identity=("pet", "left", "full", 0, ""), canonical_x_flipped=True,
    ), spec=replace(pose.spec))
    return right, left


def test_filtered_walk_directions_use_disjoint_cells_with_the_same_frame_index(sheet, monkeypatch):
    _, pose, calls, _ = sheet
    right, left = _walk_poses(pose)
    monkeypatch.setattr(idle, "_can_reserve", lambda *args, paired: paired)
    atlas = idle.IdleAtlas(right, None, None, paired=True)
    try:
        atlas.motion = {"right": (right.spec, False), "left": (left.spec, True)}
        atlas.captured.update(range(pose.spec.frame_count))
        assert atlas.matches(right) and atlas.matches(left)
        assert not atlas.matches(replace(left, spec=right.spec))
        assert not atlas.matches(replace(left, first=pose.first + 1))
        assert not atlas.matches(replace(left, size=(60, 48)))
        wrong = SimpleNamespace(identity=left.frame.identity, canonical_x_flipped=False)
        assert not atlas.matches(replace(left, frame=wrong))
        assert atlas.reverse_start >= right.spec.frame_count
        assert atlas._cell_rect(atlas.reverse_start).top > atlas._cell_rect(pose.spec.frame_count - 1).bottom
        for p, page in [(right, 0), (left, atlas.reverse_start), (right, 0)]:
            calls.clear()
            atlas.play(None, None, None, replace(p, clock=None))
            assert atlas.hit_cell(p.mask, -1) == pose.first
            offsets = [args[0] for _, _, label, args in calls if label == "SetOffset(hold)"]
            assert offsets == [-v for v in atlas._offset(page)]
            assert atlas._page == page
        atlas.play(None, None, None, right)
        calls.clear()
        atlas.play(None, None, None, left)
        assert any(label == "Commit(idle)" for _, _, label, _ in calls)
        assert atlas._page == atlas.reverse_start
        calls.clear()
        monkeypatch.setattr(idle, "perf_counter_ns", lambda: 0)
        atlas.retire(None, None, None)
        offsets = [args[0] for _, _, label, args in calls if label == "SetOffset(hold)"]
        assert offsets == [-v for v in atlas._offset(atlas.reverse_start)]
        assert not atlas.matches(left)
    finally:
        atlas.close()


def test_low_memory_never_exposes_half_a_pair_or_discards_the_running_loop(sheet, monkeypatch):
    active, pose, _, _ = sheet
    active.captured.update(range(active.spec.frame_count))
    active.play(None, None, None, pose)
    right, left = _walk_poses(pose)
    claims = []
    monkeypatch.setattr(idle, "_can_reserve", lambda adapter, cost, *, paired: claims.append((cost, paired)))
    display = object.__new__(dcomp.DCompPresenter)
    display._idle_atlas = active
    display._visible = True
    display._sc_size = pose.size
    display._multithread = C.c_void_p(1)
    display._closed = False
    display._visual_hwnd = 1
    display._dcomp_dev = C.c_void_p(1)
    display._adapter = C.c_void_p(1)
    display._idle_retry_after = 0
    owner = Mock()
    display.prepare_walk(right, {"right": (right.spec, False), "left": (left.spec, True)}, owner)
    owner.prime_idle.assert_not_called()
    assert len(claims) == 1 and claims[0][1]
    assert not display._motion_sheets
    assert display._idle_atlas is active and active.active
    assert set(idle._reservations) == {active}


def test_landing_then_interaction_keeps_the_original_idle_sheet(sheet, monkeypatch):
    resting, pose, _, _ = sheet
    resting.captured.update(range(resting.spec.frame_count))
    resting.play(None, None, None, pose)
    right, left = _walk_poses(pose)
    monkeypatch.setattr(idle, "_can_reserve", lambda *args, **kw: True)
    moving = idle.IdleAtlas(right, None, None, paired=True)
    moving.motion = {"right": (right.spec, False), "left": (left.spec, True)}
    moving.captured.update(range(moving.spec.frame_count))
    display = object.__new__(dcomp.DCompPresenter)
    display._idle_atlas = resting
    try:
        moving.play(None, None, None, left, resting)
        display._cache_previous(moving)
        assert display._saved_idle is resting
        moving.detach(None, None)
        display._cache_previous(None)
        assert not moving.active and moving.mask is pose.mask
        assert display._sheet_for(left) is moving
        assert display._sheet_for(pose) is resting
        display.clear_walk()
        assert not moving.surface
        assert display._sheet_for(pose) is resting and resting.surface
    finally:
        moving.close()
        display._drop_idle()


@pytest.mark.parametrize("filled,mask,accepted", [(False, True, False), (True, False, False), (True, True, True)])
def test_neither_partial_nor_maskless_walk_readers_can_publish(sheet, filled, mask, accepted):
    atlas, pose, _, _ = sheet
    atlas.motion = {"right": (pose.spec, False)}
    display = object.__new__(dcomp.DCompPresenter)
    display._motion_sheets.append(atlas)
    primer = atlas.primer = Mock()
    primer.is_alive.return_value = True
    display.walk_pending()
    assert atlas in display._motion_sheets
    primer.publish.assert_not_called()
    if filled:
        atlas.captured.update(range(atlas.spec.frame_count))
    if mask:
        atlas.mask = pose.mask
    primer.is_alive.return_value = False
    display.walk_pending()
    primer.publish.assert_called_once_with(atlas)
    assert (atlas in display._motion_sheets) is accepted
    assert bool(atlas.surface) is accepted
    assert atlas.primer is None


def test_movement_pair_must_fit_both_the_live_adapter_and_shared_cache_budget(monkeypatch):
    mib = idle._MIB
    info = [8192, 4096]
    memory = [12288]
    monkeypatch.setattr(idle, "_reservations", WeakSet())
    monkeypatch.setattr(idle, "query_interface", lambda *args: object())
    monkeypatch.setattr(idle, "release", lambda *_: None)

    def query(ptr, slot, name, types, *args):
        if slot == 10:
            args[0]._obj.dedicated_video_memory = memory[0] * mib
            return
        assert slot == 14
        args[2]._obj[:2] = [n * mib for n in info]

    monkeypatch.setattr(idle, "_call", query)
    assert idle._can_reserve(None, 1200 * mib, paired=True)
    info[1] = 4200
    assert idle._can_reserve(None, 1200 * mib)
    assert not idle._can_reserve(None, 1200 * mib, paired=True)
    info[1] = 768
    memory[0] = 6144
    assert idle._can_reserve(None, 1200 * mib)
    base = object.__new__(idle.IdleAtlas)
    base.reserved = 110 * mib
    idle._reservations.add(base)
    assert not idle._can_reserve(None, 1200 * mib, paired=True)
    idle._reservations.discard(base)
    memory[0] = 12288
    paired = object.__new__(idle.IdleAtlas)
    paired.reverse_start = 480
    paired.reserved = 3 * 1024 * mib
    idle._reservations.add(paired)
    assert idle._can_reserve(None, 1843 * mib)
    assert not idle._can_reserve(None, 1844 * mib)
    idle._reservations.discard(paired)


@pytest.mark.parametrize("state", [
    "video", "webp", "held", "incomplete", "motion", "retired", "changed", "preview", "blocked", "closing",
])
def test_hide_keeps_only_the_matching_playing_loop(sheet, monkeypatch, state):
    atlas, pose, calls, _ = sheet
    frame = pose.frame
    frame.mirrored = False
    if state == "webp":
        atlas.video = None
        pose = replace(pose, video=None, mask=None)
    if state != "incomplete":
        atlas.captured.update(range(pose.spec.frame_count))
    atlas.play(None, None, None, replace(pose, clock=None) if state == "held" else pose)
    if state == "motion":
        atlas.motion = {"idle": (pose.spec, False)}
    atlas.retired = state == "retired"
    presenter = object.__new__(dcomp.DCompPresenter)
    presenter._idle_atlas = atlas
    presenter._saved_idle = other = idle.IdleAtlas(replace(pose, size=(64, 80)), None, None)
    assert other.surface
    presenter._motion_sheets.append(walk := Mock())
    presenter._drain_retired_visuals = Mock()
    presenter._api = Mock()
    presenter._closed = presenter._showing_snapshot = False
    presenter._visible = True
    presenter._visual_hwnd = 1
    presenter._finish_swapchain = Mock()
    window = SimpleNamespace(
        _dcomp=presenter, _current_frame=frame, _closing=state == "closing", _scale_preview=state == "preview",
        _scale_percent=100, devicePixelRatioF=lambda: 1.75, width=lambda: 310, height=lambda: 390,
        _is_media_blocked=lambda: state == "blocked", _scaled_image=QImage(), video_hw_active=False,
    )
    window._dcomp_frame_key = lambda **kw: PetWindow._dcomp_frame_key(window, **kw)
    window._dcomp_presented_key = window._dcomp_frame_key(retained=True)
    if state == "changed":
        window._scale_percent = 101
    retained = PetWindow._retained_loop(window)
    assert bool(retained) == (state in {"video", "webp"})
    calls.clear()
    presenter.hide(keep_loop=retained is not None)
    assert not presenter._visible and not presenter._video_active
    assert not other.surface
    walk.close.assert_called_once_with()
    if retained is not None:
        assert presenter._idle_atlas is atlas and atlas.active and atlas.clock is pose.clock
        presenter._finish_swapchain.assert_not_called()
        monkeypatch.setattr(idle, "perf_counter_ns", lambda: 54_000_000)
        assert atlas.index_now() == 3
        assert not calls
    else:
        assert presenter._idle_atlas is None and not atlas.surface
        presenter._finish_swapchain.assert_called_once_with(False)


@pytest.mark.parametrize("fps,reflected", [(16.667, True), (34.598, True), (60.0, False)])
def test_movement_clock_uses_authored_durations_and_its_own_mask(monkeypatch, fps, reflected):
    from shiyi_desktop_pet import pet_window

    class Source:
        frame_count = 180

    video = Source()
    video.fps = fps
    spec = AnimationSpec(0, 12, 17, 1, frame_durations=(31, 29, 30) * 4)
    layer = SimpleNamespace(frame_map=None, opacity_percent=76)

    def move(key, side, clip):
        return SimpleNamespace(
            action_id=key, direction=side, role=ActionRole.MOVE, spec=clip, layers=(layer,),
            mirror_of="right" if reflected and side == -1 else None,
        )

    definitions = {
        "right": move("right", 1, spec),
        "left": move("left", -1, replace(spec, movement=-1)),
        "other": move("other", -1, replace(spec, hold_ms=1)),
        "far": move("far", -1, spec),
    }

    def source(key, index):
        return video, (56 if key == "far" else 8) + index

    def cells(key, index, quality, image):
        return SimpleNamespace(
            identity=("pack", key, quality, index, ""), canonical_x_flipped=key == "left" and reflected,
        )

    book = SimpleNamespace(
        definition=definitions.get, action_ids=tuple(definitions), video_cell=source,
        is_wide_action=lambda key: False, make_strip_rendered_frame=cells,
    )
    display = Mock()
    display.walk_pending.return_value = False
    display._idle_atlas = None
    display.can_play_idle.return_value = True
    owner = SimpleNamespace(
        finished=False, video=object(), mask=object(), mask_failed=False, buffered=None, prime_idle=Mock(),
    )
    window = SimpleNamespace(
        _catalog=book, _video=owner, _dcomp=display, _video_decode_mode="auto", _video_retry_after=0,
        _pose_source=None, _pose_frames={},
        video_hw_active=True, _scale_preview=False, _scale_percent=100, devicePixelRatioF=lambda: 1.0,
        _failed_video_assets=set(), _request_video=Mock(), _valid_video_output=lambda *a, **kw: True,
    )
    monkeypatch.setattr(pet_window, "surface_sizes", lambda *args: (64, 64, 64, 64))
    assert PetWindow.prepare_walk_sheet(window, "right", "full")
    incoming, aliases, reader = display.prepare_walk.call_args.args
    assert reader is owner and incoming.spec is spec and incoming.opacity == .76
    assert aliases == {"right": (spec, False), "left": (definitions["left"].spec, reflected)}
    mask = object()
    clip = SimpleNamespace(video=video, complete=True, retired=False, mask=mask, matches=lambda p: True)
    display.walk_for.return_value = clip
    pose = PetWindow._prepare_idle_pose(window, "left", 5, "full", idle.IdleClock(0, 1, 0, 0))
    assert pose.mask is mask and pose.first == 8 and pose.spec.durations == spec.durations
    assert PetWindow._has_idle_mask(window, pose)
    assert PetWindow._park_idle_reader(window, "left", pose)
    window._request_video.assert_not_called()
    clip.complete = False
    assert not PetWindow._has_idle_mask(window, pose)
    assert PetWindow._prepare_idle_pose(window, "left", 5, "full", None) is None
    display.walk_for.return_value = None
    assert not PetWindow._has_idle_mask(window, pose)


@pytest.mark.parametrize("case", ["video", "webp", "held", "wrong", "visible", "retired", "fault"])
def test_hidden_speed_command_retimes_only_a_running_matching_sheet(sheet, monkeypatch, case):
    from shiyi_desktop_pet.pet_instance import PetInstance

    atlas, pose, calls, _ = sheet
    if case == "webp":
        atlas.video = None
        pose = replace(pose, video=None, mask=None)
    if case == "held":
        pose = replace(pose, clock=None)
    atlas.captured.update(range(atlas.spec.frame_count))
    atlas.play(None, None, None, pose)
    atlas.retired = case == "retired"
    presenter = object.__new__(dcomp.DCompPresenter)
    presenter._idle_atlas = atlas
    presenter._closed = False
    presenter._visible = case == "visible"
    presenter._visual_hwnd = 12
    presenter._dcomp_dev = C.c_void_p(70)
    presenter._dcomp_visual = presenter._swapchain = None
    window = SimpleNamespace(
        isVisible=lambda: False, _current_frame=pose.frame, _dcomp=presenter,
        _retained_loop=lambda **kw: atlas, _request_video=Mock(),
        _video_opening_target=None, _video_pose_target=None, _idle_pose=None,
    )
    window.retime_loop = lambda *args: PetWindow.retime_loop(window, *args)
    clock = idle.IdleClock(125.0, 1.25, 1000, 1_000_000_000)
    state = SimpleNamespace(
        _visual_suspended=True, _started=True, _shut_down=False, _paused_idle_frame=None,
        _pending_transaction=None, _playback=SimpleNamespace(idle_clock=lambda _: clock),
        timeline=SimpleNamespace(action="walk" if case == "wrong" else "idle"), window=window,
    )
    if case == "fault":
        monkeypatch.setattr(atlas, "_create_visual", Mock(side_effect=OSError("busy")))
    calls.clear()
    previous = atlas.visual
    PetInstance._sync_animation_timer_pacing(state)
    assert not calls and atlas.clock is pose.clock
    PetInstance._sync_animation_timer_pacing(state, speed_changed=True)
    window._request_video.assert_not_called()
    if case in ("video", "webp"):
        assert atlas.clock is clock and atlas.mask is pose.mask
        assert atlas.active and atlas.visual is not previous
        assert [entry[2] for entry in calls].count("Commit(idle)") == 1
    else:
        assert not calls and atlas.visual is previous and atlas.clock is pose.clock


@pytest.mark.parametrize("keep", [True, False])
def test_hidden_decoder_change_defers_retiring_only_a_verified_loop(keep):
    window = SimpleNamespace(
        _video_decode_mode="auto", _enable_dcomp=True, _failed_video_assets=set(),
        _catalog=SimpleNamespace(has_video=True), isVisible=lambda: False, _current_frame=object(),
        _video_opening_target=None, _retained_loop=lambda: object() if keep else None,
        release_video=Mock(), video_frame_available=Mock(), _present_current_frame=Mock(),
    )
    PetWindow.set_video_decode_mode(window, "webp_only")
    window.release_video.assert_called_once_with(keep_hit=keep, retire_idle=not keep)
    window._present_current_frame.assert_not_called()
    window.video_frame_available.emit.assert_called_once_with()


@pytest.mark.parametrize("result", ["video", "webp", "deadline", "partial", "denied", "reclaimed", "speed", "closed", "rejected"])
def test_decoder_handoff_keeps_the_visible_sheet_until_replacement_is_complete(sheet, monkeypatch, result):
    current, old, calls, _ = sheet
    worker = Mock()
    worker.is_alive.return_value = True
    target = replace(old, video=None, mask=None, first=0, prime=Mock(return_value=worker))
    if result == "video":
        current.video = None
        old, target = target, replace(old, prime=target.prime)
        current.key, current.first = old.key, old.first
    current.captured.update(range(old.spec.frame_count))
    if old.video is None:
        current._alpha.update(dict.fromkeys(current.captured, QImage(2, 2, QImage.Format.Format_MonoLSB)))
    current.play(None, None, None, old)
    display = object.__new__(dcomp.DCompPresenter)
    display._idle_atlas = current
    display._closed = display._showing_snapshot = display._geometry_dirty = display._commit_pending = False
    display._visual_hwnd = 1
    display._visible = display._multithread = display._video_support_enabled = True
    display._video_shader_failed = False
    display._dcomp_dev = C.c_void_p(90)
    display._dcomp_visual = display._adapter = display._swapchain = None
    display._sc_size = old.size
    display._last_rect = (0, 0, *old.size)
    display._last_matrix = (1., 0., 0., 1., 0., 0.)
    display._idle_device_check = float("inf")
    display._drain_retired_visuals = Mock()
    assert display.continue_until_redraw(old.frame)
    previous = current.visual
    calls.clear()
    if result == "deadline":
        current.decoder_until = 0
    elif result in {"denied", "reclaimed"}:
        reserve = Mock(side_effect=[False, result == "reclaimed"])
        monkeypatch.setattr(idle, "_can_reserve", reserve)
        assert display.stage_idle_decoder(target)
        assert display.stage_idle_decoder(target)
        assert current.active and current.visual is previous and not calls
        assert display._saved_idle is None and reserve.call_count == 1
        target.prime.assert_not_called()
        display._decoder_retry_after = 1
    elif result == "speed":
        target = replace(target, clock=replace(old.clock, stretch=1.25))
    elif result == "rejected":
        target.prime.side_effect = OSError("reader unavailable")
    try:
        if result in {"deadline", "denied", "speed", "rejected"}:
            assert not display.stage_idle_decoder(target)
            assert current.active and current.visual is previous and current.mask is old.mask
            assert not calls and display._saved_idle is None
            return
        assert display.stage_idle_decoder(target)
        staged = display._saved_idle
        assert staged is not current and not staged.active and not display.can_play_idle(target)
        assert display.stage_idle_decoder(target)
        target.prime.assert_called_once_with(target, staged)
        assert current.visual is previous and current.mask is old.mask and not calls
        if result == "closed":
            display.retire_idle()
            worker.cancel.assert_called_once_with()
            assert not staged.surface and display._saved_idle is None and current.clock is None
            return
        worker.is_alive.return_value = False
        count = old.spec.frame_count - int(result == "partial")
        worker.publish.side_effect = lambda active: active.captured.update(range(count))
        assert not display.stage_idle_decoder(target)
        assert current.active and current.visual is previous and not calls
        if result == "partial":
            assert not staged.surface and not display.can_play_idle(target)
            return
        assert display.can_play_idle(target) and display.play_idle(target)
        assert staged.active and display._idle_atlas is staged and staged.mask is target.mask
        assert not current.active and current.surface and display._saved_idle is current
        assert not current.retired and not current.decoder_until and current.clock is None
        assert [entry[2] for entry in calls].count("Commit(idle)") == 1

        # Reversing a preference, cancelling, or briefly hiding cannot evict
        # the validated copy. The replacement still supplies a fresh mask.
        assert display.continue_until_redraw(target.frame)
        assert display.cancel_idle_decoder()
        display._api = Mock()
        display.hide(keep_loop=True)
        assert display._saved_idle is current and not current.active
        display._visible = True
        assert display.continue_until_redraw(target.frame)
        again = replace(old, prime=Mock(), mask=object() if old.video is not None else None)
        assert not display.stage_idle_decoder(again)
        again.prime.assert_not_called()
        assert display.play_idle(again) and display._idle_atlas is current
        assert current.active and current.mask is again.mask
        assert [entry[2] for entry in calls].count("Commit(idle)") == 2
        display.retire_idle()
        assert display._saved_idle is None and not staged.surface
    finally:
        display._drop_idle()


@pytest.mark.parametrize("state", ["mask", "partial", "motion", "direction", "size", "spec", "pack", "same", "active"])
def test_discard_unusable_alternate_decoder_copy(sheet, state):
    source, pose, _, _ = sheet
    source.captured.update(range(pose.spec.frame_count))
    source.mask = pose.mask
    destination = replace(pose, video=None, mask=None, first=0)
    current = idle.IdleAtlas(destination, None, None)
    try:
        current.captured.update(range(pose.spec.frame_count))
        current.play(None, None, None, destination)
        assert source.alternate_for(current)
        if state == "mask":
            source.mask = None
        elif state == "partial":
            source.captured.remove(2)
        elif state == "motion":
            source.motion = {"idle": (pose.spec, False)}
        elif state == "direction":
            source.key = (pose.key[0], True, *pose.key[2:])
        elif state == "size":
            source.size = (34, 56)
        elif state == "spec":
            source.spec = replace(pose.spec)
        elif state == "pack":
            source.key = (("other", "idle", "full"), *pose.key[1:])
        elif state == "same":
            current.video = object()
        else:
            source.play(None, None, None, pose)
        assert not source.alternate_for(current)
    finally:
        current.close()


@pytest.mark.parametrize("source", ["waiting", "cleared", "other", "different-clock", "detached"])
def test_pending_reader_cannot_repaint_an_old_cell_over_the_running_loop(sheet, source):
    atlas, pose, _, _ = sheet
    atlas.captured.update(range(pose.spec.frame_count))
    atlas.play(None, None, None, pose)
    if source == "detached":
        atlas.forget_visual()
    window = SimpleNamespace(
        _catalog=SimpleNamespace(pet_id="pet"), _dcomp=SimpleNamespace(_idle_atlas=atlas),
        _video=None, _video_decode_mode="auto", _retiring_video=object(),
        _waiting_video=pose.video if source != "cleared" else None,
        _retained_loop=lambda: atlas,
    )
    window.covers_idle = lambda *args: PetWindow.covers_idle(window, *args)
    action = "other" if source == "other" else "idle"
    clock = replace(pose.clock, stretch=1.25) if source == "different-clock" else pose.clock
    assert PetWindow.wait_for_idle_video(window, action, 4, "full", clock) == (source == "waiting")
    if source == "waiting":
        assert not window.covers_idle("idle", "reduced", clock)
        assert window.covers_idle("idle", "full", clock)
        display = object.__new__(dcomp.DCompPresenter)
        display._idle_atlas = atlas
        assert display.continue_until_redraw(pose.frame)
        pending = replace(pose, video=None, mask=None, first=0)
        display._saved_idle = staged = idle.IdleAtlas(pending, None, None)
        staged.captured.update(range(pose.spec.frame_count))
        assert staged.surface and not staged._alpha
        assert window.covers_idle("idle", "full", clock)
        assert display.cancel_idle_decoder()
        assert not atlas.retired and not atlas.decoder_until and atlas.clock is clock
        assert not staged.surface
        assert not display.cancel_idle_decoder()
        assert display.continue_until_redraw(pose.frame)
        atlas.decoder_until = 0
        assert not window.covers_idle("idle", "full", clock)
        assert not display.cancel_idle_decoder()


def test_late_reader_reopens_at_the_visible_phase_without_repainting_the_old_pose(sheet, monkeypatch):
    atlas, pose, _, _ = sheet
    atlas.captured.update(range(pose.spec.frame_count))
    atlas.play(None, None, None, pose)
    watcher = SimpleNamespace(finished=True)
    window = SimpleNamespace(
        _retiring_videos=[watcher], _retiring_video=watcher, _waiting_video=pose.video,
        _video=None, _closing=False, presentation_active=False, _current_frame=pose.frame,
        _catalog=SimpleNamespace(has_video=True), _video_decode_mode="auto", isVisible=lambda: True,
        _is_media_blocked=lambda: False, _video_source=lambda _: (pose.video, pose.first + pose.index),
        _retained_loop=lambda: atlas, _request_video=Mock(), _present_current_frame=Mock(),
    )
    monkeypatch.setattr(idle, "perf_counter_ns", lambda: 54_000_000)
    PetWindow._on_video_ready(window, watcher)
    window._request_video.assert_called_once_with("idle", 3)
    window._present_current_frame.assert_not_called()
    assert window._waiting_video is None and window._retiring_video is None and not window._retiring_videos
    assert pose.index == 2 and atlas.clock is pose.clock


@pytest.mark.parametrize("speeds", [(.75, 1.25, 1.0), (1.25, .75, 1.25), (1.0, .75, 1.0)])
def test_speed_switch_keeps_queued_cells_and_joins_exact_authored_period(sheet, monkeypatch, speeds):
    atlas, pose, calls, _ = sheet
    atlas.captured.update(range(pose.spec.frame_count))
    monkeypatch.setattr(idle, "_native_rate", None)
    monkeypatch.setattr(idle.IdleClock, "begin_ticks", lambda self, period, **kw: 1234)
    start = 83_000_000_000_000
    sample = start + round((pose.spec.cycle_ms * 431 + 72) * speeds[0] * 1e6)
    monkeypatch.setattr(idle, "perf_counter_ns", lambda: sample)
    old = idle.IdleClock(0, speeds[0], 0, start)
    atlas.play(None, None, None, replace(pose, clock=old))
    for stretch in speeds[1:]:
        now = sample
        epoch = now - round((now - old.start_ns) * stretch / old.stretch)
        clock = idle.IdleClock(0, stretch, 0, epoch)
        expected = []
        for offset in range(36):
            sample = now + offset * 1_000_000
            expected.append(atlas.hit_cell(pose.mask, 0))
        sample = now
        calls.clear()
        atlas.play(None, None, None, replace(pose, clock=clock))
        change = atlas._rate
        assert change is not None
        assert change.boundaries[0] <= now < now + 35_000_000 < change.boundaries[-1]
        assert not atlas._refresh_ns or atlas._refresh_ns >= change.boundaries[-1]
        period = pose.spec.cycle_ms * stretch / 1000
        lead = (change.boundaries[-1] - change.boundaries[0]) / 1e9
        repeats = [entry[3] for entry in calls if entry[2] == "AddRepeat"]
        assert repeats == [(lead + period, period)] * 2
        steps = list(change.steps(pose.spec, clock))
        assert len(steps) == len(change.boundaries) - 1 + pose.spec.frame_count
        assert steps[0][0] == 0
        assert all(t < u and j == (i + 1) % pose.spec.frame_count
                   for (t, i), (u, j) in zip(steps, steps[1:]))
        for offset, cell in enumerate(expected):
            sample = now + offset * 1_000_000
            assert atlas.hit_cell(pose.mask, 0) == cell
        for offset in (0, 16, 48, 120, 16_000):
            sample = change.boundaries[-1] + offset * 1_000_000
            elapsed = int((sample - epoch) / (stretch * 1e6))
            assert atlas.index_now() == pose.spec.frame_index_at(elapsed)
        sample = now + 97_000_000
        old = clock
    atlas.forget_visual()
    assert atlas._rate is None and not atlas.active


@pytest.mark.parametrize("before,after", [(1., 1.25), (1., .75), (.75, 1.25), (1.25, .75)])
def test_speed_change_during_decoder_upload_keeps_the_inflight_frames(sheet, monkeypatch, before, after):
    atlas, pose, _, _ = sheet
    monkeypatch.setattr(idle.IdleClock, "begin_ticks", lambda self, period, **kwargs: 1234)
    now = sample = 1_000_000_000_000
    monkeypatch.setattr(idle, "perf_counter_ns", lambda: sample)
    atlas.captured.update(range(pose.spec.frame_count))
    old = idle.IdleClock(0, before, 0, now - round(3021 * before * 1e6))
    new = idle.IdleClock(0, after, 0, now - round(3021 * after * 1e6))
    atlas.play(None, None, None, replace(pose, clock=old))
    atlas.retired = True
    atlas.decoder_until = float("inf")
    atlas.play(None, None, None, replace(pose, clock=new))
    assert atlas._rate is not None
    for ms in range(290):
        sample = now + ms * 1_000_000
        expected = pose.spec.frame_index_at(int(3021 + ms / before))
        assert atlas.hit_cell(pose.mask, -1) == pose.first + expected
    sample = atlas._rate.boundaries[-1]
    expected = pose.spec.frame_index_at(int((sample - new.start_ns) / (after * 1e6)))
    assert atlas.hit_cell(pose.mask, -1) == pose.first + expected


def test_restarted_loop_is_not_mistaken_for_a_speed_change(monkeypatch):
    monkeypatch.setattr(idle, "perf_counter_ns", lambda: 39_000_000_000)
    assert idle._change_rate(_pose().spec, None, idle.IdleClock(0, .75, 0, 0),
                             idle.IdleClock(0, 1.25, 0, 38_900_000_000)) is None


@pytest.mark.parametrize("case", ["match", "restart", "action", "spec", "expired", "not_retiring"])
def test_decoder_swap_keeps_only_the_same_active_speed_transition(sheet, monkeypatch, case):
    old, pose, _, _ = sheet
    old.captured.update(range(pose.spec.frame_count))
    monkeypatch.setattr(idle, "_native_rate", None)
    monkeypatch.setattr(idle.IdleClock, "begin_ticks", lambda self, period, **kw: 1234)
    start = 83_000_000_000_000
    sample = start + 90_000_000
    monkeypatch.setattr(idle, "perf_counter_ns", lambda: sample)
    old.play(None, None, None, replace(pose, clock=idle.IdleClock(0, 1.25, 0, start)))
    clock = idle.IdleClock(0, .75, 0, sample - 54_000_000)
    old.play(None, None, None, replace(pose, clock=clock))
    change = old._rate
    assert change is not None
    old.retired = case != "not_retiring"
    other = replace(pose, clock=clock, video=None, mask=None, first=0)
    if case == "restart":
        other = replace(other, clock=replace(clock, sampled_ns=sample))
    elif case == "action":
        other = replace(other, frame=SimpleNamespace(identity=("pet", "rest", "full", 2, ""), canonical_x_flipped=False))
    elif case == "spec":
        other = replace(other, spec=replace(pose.spec))
    sample = change.boundaries[-1] if case == "expired" else sample + 31_000_000
    expected = old.index_now()
    replacement = idle.IdleAtlas(other, None, None)
    try:
        replacement.captured.update(range(other.spec.frame_count))
        replacement.play(None, None, None, other, old)
        assert not old.active and replacement.active and replacement.mask is None
        if case == "match":
            assert replacement._rate is change and replacement.index_now() == expected
            for point in change.boundaries[1:]:
                sample = point - 1
                assert replacement.index_now() == change.ordinal(sample) % pose.spec.frame_count
        else:
            assert replacement._rate is None
    finally:
        replacement.close()
