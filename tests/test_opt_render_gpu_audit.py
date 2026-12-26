"""Wave 1A regressions. Count native calls and decodes instead of timing the host GPU."""

from __future__ import annotations

import ctypes
from dataclasses import replace
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QPoint, QPointF
from PySide6.QtGui import QImage

from shiyi_desktop_pet import _dcomp_presenter as dc
from shiyi_desktop_pet import _video_playback as vp
from shiyi_desktop_pet import hardware_capabilities as hw
from shiyi_desktop_pet import pet_window
from shiyi_desktop_pet._mf_video_decoder import CompactHitmask, HardwareVideoFallbackError, VideoAssetError
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.async_preloader import AsyncAtlasPreloader, SurfaceCache
from shiyi_desktop_pet.models import RenderedFrame, VideoAtlasDefinition
from shiyi_desktop_pet.pet_presentation import PetPresentation
from shiyi_desktop_pet.pet_window import PetWindow
from shiyi_desktop_pet.render_resources import PackRevision, SharedRenderResources
from shiyi_desktop_pet.resource_monitor import ProcessResourceSampler
from test_video_atlas_pipeline import _Presenter, _video_pet


def _pixels(size):
    image = QImage(size // 4, 1, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0xFFFFFFFF)
    return image


@pytest.mark.parametrize("size", [188, 244, 256])
def test_full_atlas_borrows_once_and_is_first_reclaimed(tmp_path, size):
    # Scale the low-memory tier down to bytes while keeping the same ratios.
    resources = SharedRenderResources(surface_cache_bytes=448, decode_budget_bytes=384)
    revision = PackRevision(tmp_path / "pet.json", "standard", "audit", 1)
    session = resources.open_session("main", revision)
    decode = Mock(return_value=_pixels(size))
    cache = resources.surface_cache
    try:
        assert size > resources.stream_quota_for(1)
        assert cache.put("resident", 100, 1, _pixels(96), resident=True)
        assert cache.put("older", 100, 1, _pixels(40))
        assert cache.reserve_stream_plan("opening", {"reserved": 48}, 100, 1)
        for _ in range(60):
            assert resources.read_image(revision, "main", size, decode) is decode.return_value
        assert decode.call_count == 1
        assert cache.bytes_used == 136 + size
        resources.seed_raw_image(revision, ("strip", 1), _pixels(size))
        assert not resources.raw_image_cached(revision, ("strip", 1))
        resources.seed_raw_image(revision, "too-big", _pixels(308))
        assert not resources.raw_image_cached(revision, "too-big")
        assert resources.raw_image_cached(revision, "main")
        resources.seed_raw_image(revision, "next", _pixels(184))
        assert not resources.raw_image_cached(revision, "main")
        assert resources.raw_image_cached(revision, "next")
        assert cache.put("pressure", 100, 1, _pixels(100))
        assert not resources.raw_image_cached(revision, "next")
        assert cache.get("older", 100, 1) is not None
        assert cache.get("resident", 100, 1) is not None
        assert cache.bytes_used + cache.planned_stream_bytes <= 448
        resources.invalidate_revision(revision)
        resources.seed_raw_image(revision, "main", decode.return_value)
        assert not resources.raw_image_cached(revision, "main")
    finally:
        session.detach()
        resources.shutdown()


@pytest.mark.parametrize("urgent,watch", [(True, False), (False, True), (True, True)])
def test_active_lookahead_delivers_under_cache_pressure(qtbot, urgent, watch):
    loader = AsyncAtlasPreloader(surface_cache=SurfaceCache(max_bytes=1))
    entered, finish = Event(), Event()
    pixels = _pixels(16)
    frame = RenderedFrame(pixels, pixels, pixels.rect(), QPoint(), ("current",))
    delivered = []
    loader.frameReady.connect(lambda *args: delivered.append(args))

    def render():
        entered.set()
        assert finish.wait(3)
        return frame

    try:
        loader.request_frame(frame.identity, render, 100, 1)
        assert entered.wait(3)
        if watch:
            loader.watch_frame(frame.identity, 100, 1)
        if urgent:
            loader.request_frame(frame.identity, lambda: pytest.fail("duplicate decode"), 100, 1, urgent=True)
            assert loader._active[1].urgent
        finish.set()
        qtbot.waitUntil(lambda: loader.ready_frame(frame.identity, 100, 1) is not None)
        if watch:
            qtbot.waitUntil(lambda: len(delivered) == 1)
        assert loader.surface_cache.bytes_used == 0
        assert loader.ready_frame(frame.identity, 100, 1)[0].identity == frame.identity
        loader.cancel()
        assert loader.ready_frame(frame.identity, 100, 1) is None
    finally:
        finish.set()
        loader.shutdown()


def _gpu_frame(index):
    return SimpleNamespace(texture=index + 1, width=192, height=416, subresource_index=0, is_p010=False,
                           release=Mock(), timestamp_100ns=index * 1_000_000)


@pytest.fixture
def manual_worker(monkeypatch):
    """Run the actual worker state machine with explicitly scheduled reads."""
    hw.DEFAULT_VIDEO_BREAKER.reset()
    monkeypatch.setattr(vp, "Thread", Mock())
    monkeypatch.setattr(vp, "retain_device", lambda address: address)
    monkeypatch.setattr(vp, "release", lambda ptr: None)
    monkeypatch.setattr(vp, "can_use_hardware_video", Mock(return_value=True))

    def make(video, target=0, notify=None):
        return vp.VideoPlayback(video, 42, target, "auto", None, notify or Mock())

    yield make
    hw.DEFAULT_VIDEO_BREAKER.reset()


@pytest.fixture
def video_window(qtbot, tmp_path, manual_worker):
    catalog = AnimationCatalog.load_definition(_video_pet(tmp_path))
    window = PetWindow(catalog, use_window_mask=False)
    qtbot.addWidget(window)
    window.show()
    window._dcomp = _Presenter()
    video, cell = catalog.video_cell("rest", 0)
    worker = manual_worker(video, cell, window._video_ready.emit)
    worker.mask = CompactHitmask.load(video.hitmask_path)
    window._video = worker
    window.destroyed.connect(worker.close)
    yield window, worker
    worker.finished = True
    window.release_video()


def _show_gpu(window, worker, index=0):
    _, cell = window._catalog.video_cell("rest", index)
    worker._ready[cell] = _gpu_frame(cell)
    pose = window.video_pose("rest", index, "full")
    assert pose is not None
    window.set_frame(pose, 100)
    assert window.video_hw_active and window.current_frame.image.isNull()
    return pose


def test_one_frame_late_for_sixty_reads_allows_fallback_then_exact_reclaim(video_window, monkeypatch):
    window, worker = video_window
    clock = [10.0]
    monkeypatch.setattr(vp, "monotonic", lambda: clock[0])
    catalog = window._catalog
    for i in range(60):
        index = i % 4
        _, cell = catalog.video_cell("walkRight", index)
        assert window.video_pose("walkRight", index, "full") is None
        assert window.is_video_pending_for("walkRight", index) == (i < 2)
        if i >= 2:
            window.set_frame(catalog.rendered_frame("walkRight", (i - 1) % 4), 100)
            assert worker.target == cell
        worker._ready = {cell: _gpu_frame(cell)}
        clock[0] += 1 / 60
    assert len(window._dcomp.webps) == 58
    assert not window._dcomp.draws
    pose = window.video_pose("walkRight", 3, "full")
    assert pose is not None
    window.set_frame(pose, 100)
    assert window._dcomp.draws[-1][0] == cell + 1
    assert not worker.overdue
    assert window.video_pose("walkRight", 0, "full") is None
    assert window.video_pending
    clock[0] += 0.17
    assert not window.video_pending
    worker.switch(replace(worker.video, path=worker.video.path.with_suffix(".new")), 0, "auto", None)
    assert not worker.overdue


def test_mode_switch_holds_committed_hit_and_wakes_recovery_once(video_window, monkeypatch):
    window, worker = video_window
    pose = _show_gpu(window, worker)
    hit = window._video_hit
    requested = []
    window.fallback_frame_needed.connect(requested.append)
    monkeypatch.setattr(window._catalog, "rehydrate_frame", Mock(side_effect=AssertionError("GUI decode")))
    window.set_video_decode_mode("webp_only")
    window._present_current_frame()
    assert requested == [pose]
    assert window._video_hit == hit and window.body_hit_test(QPointF(25, 25))
    assert not window.video_hw_active and not window._dcomp.webps
    assert worker.mask is None
    window.hide()
    window.show()
    assert requested == [pose, pose]
    assert window._video_hit == hit
    window._catalog.rehydrate_frame.assert_not_called()


def test_eviction_after_residency_check_never_enters_gui_reader(video_window, qtbot, monkeypatch):
    window, worker = video_window
    _show_gpu(window, worker)
    catalog = window._catalog
    atlas = catalog._atlas_cache
    read = atlas._read
    threads = []
    gui = get_ident()

    def evict(*args):
        catalog.clear_frame_cache()
        return True

    def record(*args):
        threads.append(get_ident())
        return read(*args)

    monkeypatch.setattr(catalog, "video_source_resident", evict)
    monkeypatch.setattr(atlas, "_read", record)
    window.set_video_decode_mode("webp_only")
    qtbot.waitUntil(lambda: not window.current_frame.image.isNull())
    assert len(threads) == 1 and gui not in threads


def test_worker_device_loss_repaints_retained_cpu_frame(video_window, monkeypatch):
    window, worker = video_window
    frame = window._catalog.rendered_frame("rest", 0)
    worker._ready[worker.target] = _gpu_frame(worker.target)
    window.set_frame(frame, 100)
    assert window.video_hw_active
    presenter = window._dcomp
    presenter.recover_video_device = Mock()
    worker.lost_device = worker.finished = True
    window._on_video_ready(worker)
    presenter.recover_video_device.assert_called_once_with()
    assert window._video is None and len(presenter.webps) == 1
    assert not hw.DEFAULT_VIDEO_BREAKER.is_tripped(worker.video.codec)


def test_unwired_cold_recovery_runs_off_gui_and_rejects_stale_frame(video_window, qtbot, monkeypatch):
    window, worker = video_window
    _show_gpu(window, worker)
    catalog = window._catalog
    catalog.clear_frame_cache()
    entered, finish = Event(), Event()
    main_thread = get_ident()
    original = catalog.rehydrate_frame
    reads = []

    def restore(frame):
        reads.append(get_ident())
        entered.set()
        assert finish.wait(3)
        return original(frame)

    monkeypatch.setattr(catalog, "rehydrate_frame", restore)
    try:
        window.set_video_decode_mode("webp_only")
        assert entered.wait(3)
        assert window.current_frame.image.isNull() and reads[0] != main_thread
        second = catalog.make_strip_rendered_frame("rest", 1, "full", QImage())
        window.set_frame(second, 100)
        committed = []
        window.after_frame_presented(lambda: committed.append(window.current_frame.identity))
    finally:
        finish.set()
    qtbot.waitUntil(lambda: not window.current_frame.image.isNull())
    assert committed == [second.identity]
    assert len(reads) == 2 and main_thread not in reads
    assert len(window._dcomp.webps) == 1


def test_cached_webp_switch_never_rehydrates(video_window, monkeypatch):
    window, worker = video_window
    pose = _show_gpu(window, worker)
    dpr = window.devicePixelRatioF()
    cap = window._cap_to_native(pose, 100, dpr)
    cached = _pixels(128)
    window._surface_cache.put(pose.identity, 100, dpr, cached, cap_to_native=cap)
    monkeypatch.setattr(window._catalog, "rehydrate_frame", Mock(side_effect=AssertionError))
    window.set_video_decode_mode("webp_only")
    assert window._dcomp.webps[-1][0] is cached
    window._catalog.rehydrate_frame.assert_not_called()


def test_close_has_one_deadline_and_prunes_even_unrelated_workers(video_window, monkeypatch):
    window, worker = video_window
    monkeypatch.setattr(pet_window, "monotonic", lambda: 5.0)
    worker.join = Mock(return_value=False)
    stale = SimpleNamespace(finished=True)
    window.begin_close()
    assert not window.wait_for_video_workers()
    assert worker.join.call_args.kwargs["timeout"] == pytest.approx(0.35)
    assert not window.wait_for_video_workers(deadline=4.0)
    worker.join.assert_called_with(timeout=0.0)
    assert not window.wait_for_video_workers(deadline=8.0)
    worker.join.assert_called_with(timeout=3.0)
    window._retiring_videos.append(stale)
    window._on_video_ready(stale)
    assert window._retiring_videos == [worker]
    worker.finished = True
    window._on_video_ready(worker)
    assert not window._retiring_videos and window._retiring_video is None
    assert worker.mask is None


@pytest.mark.parametrize("fault", ["missing", "container", "read", "eof", "hardware"])
def test_decoder_failure_scope(manual_worker, tmp_path, monkeypatch, fault):
    path = tmp_path / "movie.mp4"
    if fault != "missing":
        path.write_bytes(b"test")
    video = VideoAtlasDefinition(path, "h264", frame_count=3)
    worker = manual_worker(video)
    reader = Mock()
    reader.__enter__ = Mock(return_value=reader)
    reader.__exit__ = Mock(return_value=False)
    reader.read_next_frame.return_value = None
    factory = Mock(return_value=reader)
    if fault == "container":
        factory.side_effect = VideoAssetError("bad container")
    if fault == "read":
        reader.read_next_frame.side_effect = OSError("asset read")
    if fault == "hardware":
        factory.side_effect = HardwareVideoFallbackError("decoder init")
    monkeypatch.setattr(vp, "MFVideoAtlasReader", factory)
    worker._run()
    assert worker.finished
    assert worker.failed_asset == (fault != "hardware")
    assert hw.DEFAULT_VIDEO_BREAKER.is_tripped("h264") == (fault == "hardware")


def test_transient_present_does_not_disable_other_pets(video_window, monkeypatch):
    window, worker = video_window
    _show_gpu(window, worker)
    monkeypatch.setattr(window._dcomp, "present_video_frame", lambda *a, **kw: False)
    window._present_current_frame()
    assert not hw.DEFAULT_VIDEO_BREAKER.is_tripped(worker.video.codec)
    assert window._video is None and window._dcomp.webps


def test_device_loss_backoff_is_local_and_bounded(monkeypatch):
    breaker = hw.VideoDecodeCircuitBreaker()
    clock = [0.0]
    monkeypatch.setattr(hw, "monotonic", lambda: clock[0])
    breaker.record_device_failure("av1", 42, "device removed")
    assert breaker.is_tripped("av1", device=42)
    assert not breaker.is_tripped("av1", device=43)
    clock[0] += 1.1
    assert not breaker.is_tripped("av1", device=42)
    breaker.record_failure("av1", "unsupported codec")
    breaker.forget_device(42)
    assert breaker.is_tripped("av1")


def test_sixty_pose_and_present_pairs_probe_one_live_device(monkeypatch, video_window):
    window, worker = video_window
    device = worker.device
    profile = replace(hw._fallback_profile(), hw_codecs=frozenset({"av1_8"}))
    calls = []
    monkeypatch.setattr(hw, "_live_devices", {})
    monkeypatch.setattr(hw, "_adapter_profiles", {(1, 2, 0, 0): profile})
    monkeypatch.setattr(hw, "com_call", lambda _, slot, *a: calls.append(slot) or 0)
    monkeypatch.setattr(hw, "query_interface", lambda *args: ctypes.c_void_p(100))
    monkeypatch.setattr(hw, "release", lambda ptr: None)
    monkeypatch.setattr(hw, "_adapter_desc", lambda dev: SimpleNamespace(adapter_luid=SimpleNamespace(low=1, high=2)))
    hw.register_video_device(device)
    for i in range(60):
        assert hw.can_use_hardware_video("av1", d3d_device=device)
        assert hw.can_use_hardware_video("av1", d3d_device=ctypes.c_void_p(device))
        _show_gpu(window, worker, i % 2)
    assert calls == [39, 37, 38]
    vp.can_use_hardware_video.assert_not_called()  # The existing worker already passed preflight.
    assert len(window._dcomp.draws) == 60
    hw.unregister_video_device(device)
    hw.register_video_device(device)  # COM reused the same address.
    assert hw.probe_hardware_capabilities(device) is profile
    assert calls == [39, 37, 38] * 2
    hw.unregister_video_device(device)


def test_sampler_uses_published_snapshot_during_probe(monkeypatch):
    snapshot = replace(hw._fallback_profile(), summary_label="previous snapshot")
    monkeypatch.setattr(hw, "_default_profile", snapshot)
    monkeypatch.setattr(hw, "probe_hardware_capabilities", Mock(side_effect=AssertionError("blocking probe")))
    sampler = ProcessResourceSampler()
    try:
        with hw._probe_lock:
            assert sampler.sample().hw_summary == snapshot.summary_label
            monkeypatch.setattr(hw, "_default_profile", None)
            assert sampler.sample().hw_summary
            assert sampler.sample(include_capabilities=False).hw_summary == ""
    finally:
        sampler.close()


@pytest.mark.parametrize("landing", [10, 61, None])
def test_seek_decodes_forward_and_notifies_once_for_five_cells(manual_worker, tmp_path, landing):
    video = VideoAtlasDefinition(tmp_path / "movie.mp4", "av1", frame_count=100, fps=10)
    notify = Mock()
    worker = manual_worker(video, 60, notify)
    position = [0]
    seeks, starts = [], []

    def seek(ts):
        seeks.append(ts)
        assert len(seeks) == 1
        position[0] = landing

    def start():
        starts.append(0)
        position[0] = 0

    def read():
        index = position[0]
        if index is None:
            return None
        position[0] += 1
        return _gpu_frame(index)

    worker._condition.wait = lambda: setattr(worker, "_closed", True)
    reader = SimpleNamespace(seek_position=seek, seek_start=start, read_next_frame=read)
    worker._decode(reader, video, 0)
    assert seeks == [60_000_000]
    assert len(starts) == (landing != 10)
    assert tuple(worker._ready) == (60, 61, 62, 63, 64)
    assert worker._ready[60].texture == 61
    notify.assert_called_once_with(worker)


def test_generation_change_while_seeking_discards_old_sample(manual_worker, tmp_path):
    video = VideoAtlasDefinition(tmp_path / "movie.mp4", "av1", frame_count=100, fps=10)
    notify = Mock()
    worker = manual_worker(video, 60, notify)
    frame = _gpu_frame(60)

    def read():
        worker.switch(replace(video, path=tmp_path / "next.mp4"), 0, "auto", None)
        return frame

    worker._decode(SimpleNamespace(seek_position=Mock(), read_next_frame=read), video, 0)
    assert not worker._ready
    frame.release.assert_called_once_with()
    notify.assert_not_called()


def test_process_bytecode_cache_builds_distinct_device_shaders(monkeypatch):
    from shiyi_desktop_pet import _video_shader as shader

    blob = ctypes.create_string_buffer(b"a\0bc")
    compiles, creates = [], []

    def compile_shader(source, size, name, defines, include, entry, target, flags, flags2, out, error):
        compiles.append((target, flags))
        out._obj.value = 111
        return 0

    def call(ptr, slot, restype, args, *values):
        if slot == 3:
            return ctypes.addressof(blob)
        if slot == 4:
            return 4
        creates.append((ptr.value, slot, values[0]))
        return 0

    monkeypatch.setattr(shader.ctypes, "WinDLL", lambda name: SimpleNamespace(D3DCompile=compile_shader))
    monkeypatch.setattr(shader, "_com_call", call)
    monkeypatch.setattr(shader, "_com_release", lambda p: None)
    shader._shader_bytecode.cache_clear()
    try:
        for device in (7, 8):
            instance = object.__new__(shader._VideoShader)
            instance._device = ctypes.c_void_p(device)
            instance._vs, instance._ps = ctypes.c_void_p(), ctypes.c_void_p()
            instance._create_shaders()
        assert compiles == [(b"vs_5_0", 0), (b"ps_5_0", 0)]
        assert creates == [(device, slot, b"a\0bc") for device in (7, 8) for slot in (12, 15)]
        shader._shader_bytecode(shader._VS_SOURCE, b"vs_5_0", 1)
        assert compiles[-1] == (b"vs_5_0", 1)
    finally:
        shader._shader_bytecode.cache_clear()


def test_one_rtv_per_backbuffer_released_before_resize_swap_and_close(monkeypatch):
    from shiyi_desktop_pet import _video_shader as shader

    events = []
    instance = object.__new__(shader._VideoShader)
    instance._device = ctypes.c_void_p(5)
    instance._backbuffer_address = None
    for attr in ("_rtv", "_texture", "_luma", "_chroma", "_params", "_sampler", "_ps", "_vs"):
        setattr(instance, attr, ctypes.c_void_p())

    def call(ptr, slot, restype, args, *values):
        if slot == 9:
            events.append("create")
            values[-1]._obj.value = 10
        elif slot == 13:
            events.append("resize")
        return 0

    def release(ptr):
        if ptr.value:
            events.append("release")
            ptr.value = None

    monkeypatch.setattr(shader, "_com_call", call)
    monkeypatch.setattr(shader, "_com_release", release)
    monkeypatch.setattr(dc, "_com_call", call)
    monkeypatch.setattr(dc, "_com_release", release)
    presenter = object.__new__(dc.DCompPresenter)
    presenter._video_shader = instance
    presenter._swapchain = ctypes.c_void_p(7)
    presenter._sc_size = (20, 20)
    for _ in range(60):
        assert instance._render_target(ctypes.c_void_p(9)).value == 10
    assert events == ["create"]
    presenter._ensure_swapchain(40, 40)
    assert events == ["create", "release", "resize"]
    instance._render_target(ctypes.c_void_p(9))
    presenter._create_visual_hwnd = Mock(side_effect=OSError("swap failed"))
    with pytest.raises(OSError):
        presenter._present_atomic_geometry_swap(Mock(), (1, 1), (0, 0, 1, 1), 1, 1, False)
    assert events[-2:] == ["create", "release"]
    instance._render_target(ctypes.c_void_p(11))
    instance.close()
    assert events[-2:] == ["create", "release"]


def test_transaction_restores_original_region_and_style_on_alpha_failure():
    original = dc._WS_EX_LAYERED | dc._WS_EX_TOOLWINDOW
    state = SimpleNamespace(ex=original, region=None)
    handles = iter([11, 22])
    api = SimpleNamespace()
    api.gdi32 = SimpleNamespace(CreateRectRgn=lambda *a: next(handles), DeleteObject=Mock())
    api.get_window_long = lambda *a: state.ex

    def set_style(hwnd, key, ex):
        previous, state.ex = state.ex, ex
        return previous

    api.set_window_long = set_style
    api.user32 = SimpleNamespace(
        GetWindowRgn=lambda *args: 2,
        SetWindowRgn=lambda hwnd, rgn, redraw: setattr(state, "region", rgn) or 1,
        SetLayeredWindowAttributes=lambda *args: False,
    )
    presenter = object.__new__(dc.DCompPresenter)
    presenter._api, presenter._pet_hwnd = api, 8
    with pytest.raises(OSError):
        presenter._configure_pet_hit_window()
    assert state.ex == original and state.region == 11
    assert not presenter._pet_layered_configured and presenter._click_through is None
    presenter._restore_pet_hit_window()
    api.gdi32.DeleteObject.assert_not_called()


def test_failed_click_through_rolls_back_without_caching_success():
    presenter = object.__new__(dc.DCompPresenter)
    presenter._closed = False
    presenter._pet_layered_configured = True
    presenter._click_through = False
    presenter._pet_hwnd = 42
    presenter._api = SimpleNamespace(
        get_window_long=lambda *args: dc._WS_EX_LAYERED, set_window_long=Mock(return_value=1),
        gdi32=SimpleNamespace(CreateRectRgn=lambda *a: 7, DeleteObject=Mock()),
        user32=SimpleNamespace(SetWindowRgn=Mock(return_value=0)),
    )
    with pytest.raises(OSError):
        presenter.set_click_through(True)
    assert presenter._click_through is False
    presenter._api.gdi32.DeleteObject.assert_called_once_with(7)
    presenter._api.set_window_long.assert_called_with(42, dc._GWL_EXSTYLE, dc._WS_EX_LAYERED)
    presenter._api.user32.SetWindowRgn.return_value = 1
    presenter.set_click_through(True)
    assert presenter._click_through is True


@pytest.mark.parametrize("capture", ["none", "press", "drag"])
def test_late_mask_reconciles_input_without_duplicate_native_check(video_window, monkeypatch, capture):
    window, worker = video_window
    presenter = window._dcomp
    window.set_frame(window._catalog.rendered_frame("rest", 0), 100)
    window._dcomp_hwnd = int(window.winId())
    monkeypatch.setattr(window, "_dcomp_eligible", lambda: True)
    presenter.ensure_hit_window = Mock()
    presenter.set_click_through = Mock()
    monkeypatch.setattr(window, "mapFromGlobal", lambda point: QPoint(150, 25))
    window._drag_active = capture == "drag"
    window._pending_press_offset = QPointF(1, 1) if capture == "press" else None
    worker._ready[worker.target] = _gpu_frame(worker.target)
    window._on_video_ready(worker)
    assert window._video_hit == (worker.mask, worker.index)
    presenter.ensure_hit_window.assert_called_once_with()
    presenter.set_click_through.assert_called_with(capture == "none")
    window._poll_dcomp_state()
    assert presenter.ensure_hit_window.call_count == 2
    window._drag_active = False
    window._pending_press_offset = None


def test_offset_only_motion_updates_hover_and_input_geometry(video_window, monkeypatch):
    window, worker = video_window
    monkeypatch.setattr(window, "devicePixelRatioF", lambda: 2.0)
    _show_gpu(window, worker)
    window._dcomp.set_physical_offset = lambda x, y: True
    window.move(100, 100)
    origin = QPointF(window.geometry().topLeft())
    presentation = PetPresentation(window)
    point = origin + QPointF(0.25, 1.0)
    assert presentation.refresh_hover_snapshot(point)
    assert presentation.hover_snapshot.hit_test()
    emitted = []
    window.input_geometry_changed.connect(emitted.append)
    window.move_pet(origin + QPointF(0.4, 0))
    assert window.geometry().topLeft() == origin.toPoint()
    assert window.visual_offset() == QPointF(0.5, 0)
    assert emitted == [window.instance_id]
    assert presentation.refresh_hover_snapshot(point)
    assert not presentation.hover_snapshot.hit_test()
    assert not window.body_hit_test(QPointF(0.25, 1))
    assert window.body_hit_test(QPointF(0.75, 1))
    window.snap_motion_origin()
    assert presentation.refresh_hover_snapshot(point)
    assert presentation.hover_snapshot.hit_test()


def test_preview_only_rescales_current_content_and_action_change_draws(video_window):
    window, worker = video_window
    pose = _show_gpu(window, worker)
    presenter = window._dcomp
    presenter.preview_scale = Mock(return_value=True)
    for scale in range(101, 111):
        window.set_frame(pose, scale, preview=True)
    assert presenter.preview_scale.call_count == 10
    assert len(presenter.draws) == 1
    window.set_frame(window._catalog.rendered_frame("walkRight", 0), 110, preview=True)
    assert presenter.preview_scale.call_count == 10 and presenter.webps


def test_preview_transform_preserves_hardware_mirror_without_swap(monkeypatch):
    presenter = object.__new__(dc.DCompPresenter)
    presenter._closed, presenter._visible = False, True
    presenter._visual_hwnd = 1
    presenter._dcomp_dev = ctypes.c_void_p(2)
    presenter._dcomp_visual = ctypes.c_void_p(3)
    presenter._swapchain = ctypes.c_void_p(4)
    presenter._sc_size = (20, 10)
    presenter._last_matrix = (-1., 0., 0., 1., 20., 0.)
    presenter._commit_pending = False
    presenter._pet_physical_rect = lambda: (10, 15, 40, 20)
    presenter._drain_retired_visuals = Mock()
    presenter._sync_geometry_rect = Mock(return_value=True)
    calls = []
    monkeypatch.setattr(dc, "_com_call", lambda ptr, slot, *args: calls.append(slot) or 0)
    assert presenter.preview_scale()
    assert presenter._last_matrix == (-2., 0., 0., 2., 40., 0.)
    assert calls == [8, 3] and presenter._swapchain.value == 4


@pytest.mark.parametrize("column,expected", [(0, (0, 3, 2, 4)), (2, (2, 4, 0, 3)), (1, (4, 0, 3, 2))])
def test_nonmonotonic_frame_map_rotates_at_exact_column(column, expected):
    entries = tuple((i, 1, col) for i, col in enumerate((4, 0, 3, 2)))
    assert tuple(e[2] for e in AnimationCatalog._order_row_entries(entries, column)) == expected
