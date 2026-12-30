"""Wave 1A regressions. Count native calls and decodes instead of timing the host GPU."""

from __future__ import annotations

import ctypes
from contextlib import contextmanager
from dataclasses import replace
import sys
from threading import Event, Thread, get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QPoint, QPointF
from PySide6.QtGui import QImage

from shiyi_desktop_pet import _dcomp_presenter as dc
from shiyi_desktop_pet import _mf_video_decoder as mf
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


@pytest.mark.skipif(sys.platform != "win32", reason="Windows COM calling convention")
def test_com_dispatch_rereads_live_slot_and_does_not_bind_interface():
    from shiyi_desktop_pet import _video_native as native

    ptr, uint = native.PTR, native.UINT
    addresses = []
    callback = ctypes.WINFUNCTYPE(uint, ptr, uint)

    @callback
    def first(this, value):
        addresses.append(this)
        return value + 1

    @callback
    def second(this, value):
        addresses.append(this)
        return value + 2

    vtable = (ptr * 2)(None, ctypes.cast(first, ptr).value)
    a, b = ptr(ctypes.addressof(vtable)), ptr(ctypes.addressof(vtable))
    left, right = ctypes.addressof(a), ctypes.addressof(b)
    assert native.com_call(ptr(left), 1, uint, (uint,), 4) == 5
    assert dc._com_call(right, 1, uint, (uint,), 9) == 10
    vtable[1] = ctypes.cast(second, ptr).value
    assert native.com_call(ptr(left), 1, uint, (uint,), 4) == 6
    assert addresses == [left, right, left]
    with pytest.raises(ValueError):
        native.com_call(ptr(), 1, uint, (uint,), 4)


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


@pytest.mark.parametrize("case", [
    "complete", "close", "switch", "malformed", "wrong-count", "open-error", "unexpected",
])
def test_video_mask_preparation_holds_pack_and_first_sample(manual_worker, tmp_path, monkeypatch, case):
    movie = tmp_path / "wide.mp4"
    movie.write_bytes(b"mp4")
    path = tmp_path / "click.bin"
    path.write_bytes(CompactHitmask.encode_frames([b"\x80"], 1, 1))
    clip = VideoAtlasDefinition(movie, "av1", hitmask_path=path)
    other = tmp_path / "other.bin"
    different = CompactHitmask.encode_frames([b"\0"], 1, 1)
    other.write_bytes(different)
    changed = replace(clip, hitmask_path=other)
    preparing, opened, resume, visible = Event(), Event(), Event(), Event()
    lease, threads, samples = [], [], []
    inflate = CompactHitmask.from_bytes

    def blocked(data):
        if data == different:
            return inflate(data)
        threads.append(get_ident())
        preparing.set()
        if not resume.wait(10):
            raise AssertionError("mask helper did not leave test barrier")
        if case == "unexpected":
            raise RuntimeError("simulated optional metadata failure")
        if case in ("malformed", "switch"):
            raise ValueError("bad optional mask")
        if case == "wrong-count":
            return replace(inflate(data), frame_count=2)
        return inflate(data)

    @contextmanager
    def processing():
        lease.append(True)
        try:
            yield
        finally:
            lease.pop()

    class Reader:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            if case == "open-error":
                opened.set()
                raise VideoAssetError("test source failed to open")
            return self

        def __exit__(self, *_args):
            pass

        def read_next_frame(self):
            frame = _gpu_frame(0)
            samples.append(frame)
            opened.set()
            return frame

    def notify(current):
        if current.has_ready(0):
            visible.set()

    playback = manual_worker(clip, notify=notify)
    session = SimpleNamespace(processing=processing)
    playback._session = session
    # Only the mask helper starts automatically. The test owns the decoder thread.
    monkeypatch.setattr(vp, "Thread", Thread)
    monkeypatch.setattr(vp, "_MASK_OVERLAP_BYTES", 0)
    monkeypatch.setattr(vp, "MFVideoAtlasReader", Reader)
    monkeypatch.setattr(CompactHitmask, "from_bytes", staticmethod(blocked))
    decoder = Thread(target=playback._run, daemon=True)
    decoder.start()
    try:
        assert preparing.wait(3) and opened.wait(3)
        assert lease and threads[0] not in (get_ident(), decoder.ident)
        assert not playback.finished and not playback.has_ready(0)
        if case == "switch":
            assert playback.switch(changed, 0, "auto", session)
        if case == "close":
            playback.close()
        assert not visible.is_set() and playback.mask is None and lease
        resume.set()
        if case not in ("close", "open-error"):
            assert visible.wait(3) and playback.request(0)
            assert playback.frame is samples[-1]
            assert playback.mask_failed == (case in ("malformed", "wrong-count", "unexpected"))
            if not playback.mask_failed:
                assert playback.mask.hit_test(0, 0.5, 0.5) == (case != "switch")
            else:
                assert playback.mask is None
            assert not hw.DEFAULT_VIDEO_BREAKER.is_tripped("av1")
        else:
            decoder.join(3)
            assert playback.finished and not visible.is_set()
            assert playback.failed_asset == (case == "open-error")
    finally:
        resume.set()
        playback.close()
        decoder.join(5)
    assert not decoder.is_alive() and not lease and playback.mask is None
    assert len(samples) == (0 if case == "open-error" else 2 if case == "switch" else 1)
    for sample in samples:
        sample.release.assert_called_once_with()


@pytest.mark.parametrize("case", ["small", "rejected", "changed", "missing"])
def test_hitmask_uses_checked_payload_and_inline_fallback(manual_worker, tmp_path, monkeypatch, case):
    path = tmp_path / "hit.bin"
    payload = CompactHitmask.encode_frames([b"\x80"], 1, 1)
    if case != "missing":
        path.write_bytes(payload)
    clip = VideoAtlasDefinition(tmp_path / "test.mp4", "av1", hitmask_path=path)
    playback = manual_worker(clip)
    thread = Mock()
    thread.return_value.start.side_effect = RuntimeError("thread start rejected")
    monkeypatch.setattr(vp, "Thread", thread)
    monkeypatch.setattr(vp, "_MASK_OVERLAP_BYTES", len(payload) + (case == "small"))
    if case == "changed":
        monkeypatch.setattr(vp, "_stat_regular_atlas_file", lambda *_args: len(payload) + 1)
    assert playback._prepare_mask(clip, 0) is None
    assert thread.call_count == (case == "rejected")
    assert playback.mask_failed == (case in ("changed", "missing"))
    if not playback.mask_failed:
        assert playback.mask.hit_test(0, 0.5, 0.5)
    playback.close()


@pytest.fixture
def video_window(qtbot, tmp_path, manual_worker, monkeypatch):
    # The fixture supplies a fake device. A real asynchronous default-adapter
    # probe would race the patched COM entry points when running a test alone.
    monkeypatch.setattr(pet_window, "prewarm_hardware_capabilities", Mock())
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
            monkeypatch.setattr(hw, "_prewarm_started", True)
            assert sampler.sample().hw_summary == "正在检测硬件能力…"
            monkeypatch.setattr(hw, "_prewarm_started", False)
            assert sampler.sample().hw_summary == hw._fallback_profile().summary_label
            assert sampler.sample(include_capabilities=False).hw_summary == ""
    finally:
        sampler.close()


@pytest.mark.parametrize(("bounds", "target", "expected"), [
    ((0, 184), 182, (182, 183, 0, 1, 2)),
    ((296, 480), 479, (479, 296, 297, 298, 299)),
    ((40, 43), 42, (42, 40, 41)),
    ((40, 45), 80, (80, 81, 82, 83, 84)),
    ((509, 514), 511, (511, 0, 1, 2, 3)),
])
def test_idle_lookahead_wraps_within_the_clip_and_claims_the_next_pose(
    manual_worker, tmp_path, bounds, target, expected,
):
    video = VideoAtlasDefinition(tmp_path / "shared.mp4", "av1", frame_count=512, fps=10)
    worker = manual_worker(video, target)
    assert not worker.request(target, loop=bounds)
    position = 0

    def seek(timestamp=0):
        nonlocal position
        position = timestamp // 1_000_000

    def read():
        nonlocal position
        position += 1
        return _gpu_frame(position - 1)

    def buffered():
        assert tuple(worker._ready) == expected
        assert worker.request(target, loop=bounds)
        assert worker.request(expected[1], loop=bounds)
        assert worker.frame.texture == expected[1] + 1
        assert worker.switch(video, 100, "auto", None)
        assert worker._loop is None
        worker.close()

    worker._condition.wait = buffered
    worker._decode(SimpleNamespace(seek_position=seek, seek_start=seek, read_next_frame=read), video, 0)


def test_nonzero_idle_prepares_first_pose_early_without_growing_steady_queue(manual_worker, tmp_path):
    video = VideoAtlasDefinition(tmp_path / "offset.mp4", "av1", frame_count=512, fps=10)
    loop = 296, 480
    worker = manual_worker(video, 474)
    assert not worker.request(474, loop=loop)
    seeks = []
    position = 0
    samples = {}

    def seek(timestamp):
        nonlocal position
        index = timestamp // 1_000_000
        seeks.append(index)
        position = 240 if index == 296 else index

    def read():
        nonlocal position
        frame = samples[position] = _gpu_frame(position)
        position += 1
        return frame

    def buffered():
        if worker.index < 0:
            assert tuple(worker._ready) == (474, 475, 476, 477, 478)
            assert worker.request(474, loop=loop)
        elif worker.index == 474:
            assert tuple(worker._ready) == (475, 476, 477, 478, 479, 296)
            for target in (475, 476, 477, 478, 479, 296):
                assert worker.request(target, loop=loop)
        else:
            assert worker.index == 296
            assert tuple(worker._ready) == (297, 298, 299, 300)
            worker.close()

    worker._condition.wait = buffered
    worker._decode(SimpleNamespace(seek_position=seek, read_next_frame=read), video, 0)
    assert seeks == [474, 296]
    for index in range(240, 296):
        samples[index].release.assert_called_once_with()


@pytest.mark.parametrize(("gib", "p010", "limit"), [
    (0, True, 5), (1, True, 5), (4, True, 8), (4, False, 11), (12, True, 11),
])
def test_extra_video_samples_account_for_stacked_alpha_and_bit_depth(monkeypatch, gib, p010, limit):
    profile = SimpleNamespace(dedicated_vram_bytes=gib * 1024**3)
    monkeypatch.setattr(vp, "cached_hardware_capabilities", lambda: profile)
    frame = SimpleNamespace(width=2560, height=2880, is_p010=p010)
    assert vp._video_window_limit(frame) == limit


@pytest.mark.parametrize(("fps", "length", "gib", "depth"), [
    (60, 184, 8, 11), (60, 184, 0, 5), (24, 184, 8, 5), (60, 12, 8, 5),
])
def test_only_long_fast_idle_expands_after_claim(manual_worker, tmp_path, monkeypatch, fps, length, gib, depth):
    video = VideoAtlasDefinition(tmp_path / "idle.mp4", "av1", frame_count=500, fps=fps)
    worker = manual_worker(video)
    profile = SimpleNamespace(dedicated_vram_bytes=gib * 1024**3)
    monkeypatch.setattr(vp, "cached_hardware_capabilities", lambda: profile)
    loop = 0, length
    assert not worker.request(0, loop=loop)
    samples = iter(range(depth))

    def buffered():
        if worker.index < 0:
            assert tuple(worker._ready) == tuple(range(5))
            assert worker.request(0, loop=loop)
        else:
            assert tuple(worker._ready) == tuple(range(1, depth))
            assert worker.take_idle_fallback(0) is None
            worker.close()

    worker._condition.wait = buffered
    worker._decode(SimpleNamespace(read_next_frame=lambda: _gpu_frame(next(samples))), video, 0)


def test_late_idle_seek_warns_once_for_exact_wrapped_cell(manual_worker, tmp_path, monkeypatch):
    video = VideoAtlasDefinition(tmp_path / "shared.mp4", "av1", frame_count=512, fps=60)
    worker = manual_worker(video, 470)
    loop = 296, 480
    monkeypatch.setattr(vp, "_video_window_limit", lambda frame: 11)
    now = 0.0
    monkeypatch.setattr(vp, "monotonic", lambda: now)
    assert not worker.request(470, loop=loop)
    position = 0
    seeks = []

    def seek(timestamp):
        nonlocal position
        requested = round(timestamp * 60 / 10_000_000)
        seeks.append(requested)
        position = 290 if requested == 296 else requested

    def read():
        nonlocal position, now
        if position == 290:
            assert worker.request(471, loop=loop)
            assert worker.take_idle_fallback(175) is None
        if position == 292:
            now = 0.04
            assert worker.take_idle_fallback(176) is None
            assert worker.take_idle_fallback(175) == 0
        if position == 296:
            now = 0.15
            assert worker.take_idle_fallback(175) is None
        frame = _gpu_frame(position)
        frame.timestamp_100ns = round(position * 10_000_000 / 60)
        position += 1
        return frame

    def buffered():
        if worker.index < 0:
            assert worker.request(470, loop=loop)
        else:
            assert tuple(worker._ready) == (*range(472, 480), 296, 297)
            assert worker.request(296, loop=loop)
            assert worker.take_idle_fallback(0) is None
            worker.close()

    worker._condition.wait = buffered
    worker._decode(SimpleNamespace(seek_position=seek, read_next_frame=read), video, 0)
    assert seeks == [470, 296]


def test_idle_read_hint_cannot_cross_a_handoff(manual_worker, tmp_path):
    video = VideoAtlasDefinition(tmp_path / "shared.mp4", "av1", frame_count=512, fps=60)
    worker = manual_worker(video)
    loop = 0, 184
    worker._ready[0] = _gpu_frame(0)
    assert worker.request(0, loop=loop)
    worker._idle_read = worker._generation, loop, 10, 0.0
    assert not worker.request(240)
    assert worker.take_idle_fallback(0) is None
    assert worker.switch(replace(video, path=tmp_path / "other.mp4"), 0, "auto", None)
    worker._ready[0] = _gpu_frame(0)
    assert worker.request(0, loop=loop)
    assert worker.take_idle_fallback(0) is None
    worker.close()


@pytest.mark.parametrize(("depth", "early"), [(5, True), (7, True), (8, False), (11, False)])
def test_short_idle_queue_allows_earlier_backup(manual_worker, tmp_path, monkeypatch, depth, early):
    video = VideoAtlasDefinition(tmp_path / "idle.mp4", "av1", frame_count=184, fps=60)
    worker = manual_worker(video)
    monkeypatch.setattr(vp, "_video_window_limit", lambda frame: depth)
    now = 0.0
    monkeypatch.setattr(vp, "monotonic", lambda: now)
    loop = 0, 184
    assert not worker.request(0, loop=loop)
    samples = iter(range(6))

    def buffered():
        assert worker.request(0, loop=loop)
        assert worker.request(1, loop=loop)

    def read():
        nonlocal now
        index = next(samples)
        if index == 5:
            now = 0.017
            assert worker.take_idle_fallback(1) is None
            now = 0.020
            assert worker.take_idle_fallback(1) == (5 if early else None)
            now = 0.035
            assert worker.take_idle_fallback(1) == (None if early else 5)
            assert worker.take_idle_fallback(1) is None
            worker.close()
        return _gpu_frame(index)

    worker._condition.wait = buffered
    worker._decode(SimpleNamespace(read_next_frame=read), video, 0)
    assert now == 0.035


def test_wide_expands_only_after_claim_and_shrinks_at_end_or_speed_change(manual_worker, tmp_path, monkeypatch):
    video = VideoAtlasDefinition(tmp_path / "fast.mp4", "av1", frame_count=40, fps=10)
    worker = manual_worker(video)
    profile = SimpleNamespace(dedicated_vram_bytes=8 * 1024**3)
    monkeypatch.setattr(vp, "cached_hardware_capabilities", lambda: profile)
    assert not worker.request(0, wide_end=14)
    samples = []

    def read():
        samples.append(_gpu_frame(len(samples)))
        return samples[-1]

    def buffered():
        if worker.index < 0:
            assert tuple(worker._ready) == tuple(range(5))
            assert worker.request(0, wide_end=14)
        elif worker.index == 0:
            assert tuple(worker._ready) == tuple(range(1, 11))
            for i in range(1, 7):
                assert worker.request(i, wide_end=14)
        elif worker.index == 6:
            assert tuple(worker._ready) == tuple(range(7, 14))
            assert worker.request(7)
        else:
            assert worker.index == 7 and worker._wide_end is None
            assert tuple(worker._ready) == (8, 9, 10, 11)
            samples[12].release.assert_called_once_with()
            samples[13].release.assert_called_once_with()
            worker.close()

    worker._condition.wait = buffered
    worker._decode(SimpleNamespace(read_next_frame=read), video, 0)
    assert len(samples) == 14


def test_wide_switch_releases_every_unneeded_sample_once(manual_worker, tmp_path):
    video = VideoAtlasDefinition(tmp_path / "wide.mp4", "av1", frame_count=128)
    idle = replace(video, path=tmp_path / "idle.mp4")
    worker = manual_worker(video)
    frames = [_gpu_frame(i) for i in range(11)]
    worker._ready.update(enumerate(frames))
    worker.mask = Mock()
    assert worker.request(0, wide_end=128)
    assert not worker.switch(idle, 0, "auto", None, outgoing="wide", required=(1, 2, 3, 4, 5))
    assert all(not frame.release.called for frame in frames)
    assert worker.switch(idle, 0, "auto", None, outgoing="wide", required=(1, 2, 3, 4))
    assert worker._wide_end is None and worker._ready == {}
    assert worker.buffered.frames == {i: frames[i] for i in range(1, 5)}
    assert all(not frame.release.called for frame in frames[1:5])
    for frame in (frames[0], *frames[5:]):
        frame.release.assert_called_once_with()
    worker.close()
    worker.close()
    for frame in frames:
        frame.release.assert_called_once_with()


def test_video_loop_hint_is_limited_to_contiguous_idle_poses(video_window, monkeypatch):
    window, worker = video_window
    catalog = window._catalog
    assert window.video_pose("rest", 1, "full") is None
    assert worker._loop == (0, 3)
    assert window.video_pose("walkRight", 1, "full") is None
    assert worker._loop is None
    idle = catalog.definition("rest")
    layer = replace(idle.layers[0], frame_map=(2, 0, 1))
    monkeypatch.setitem(catalog._action_map, "rest", replace(idle, layers=(layer,)))
    assert window.video_pose("rest", 0, "full") is None
    assert worker._loop is None


@pytest.mark.parametrize(("move_at", "boundary", "expected_seeks"), [
    (16, 35, [35]),   # A known sync point moves 18 frames ahead.
    (24, 35, []),     # The sequential decoder is already close.
    (16, -1, []),     # No known next sync point.
    (16, 1000, []),   # Beyond the declared clip.
])
def test_recovery_does_not_seek_back_over_decoded_samples(
    manual_worker, tmp_path, move_at, boundary, expected_seeks,
):
    video = VideoAtlasDefinition(tmp_path / "movie.mp4", "av1", frame_count=100, fps=10)
    claimed, reads, seeks, queries = [], [], [], []
    position = 0

    def notify(playback):
        assert playback.request(playback.target)
        claimed.append(playback.frame.texture - 1)

    worker = manual_worker(video, notify=notify)

    def times(timestamp):
        i = timestamp // 1_000_000
        queries.append(i)
        return (0, boundary * 1_000_000) if i < 35 else (35_000_000, 70_000_000)

    def seek(timestamp):
        nonlocal position
        position = timestamp // 1_000_000
        seeks.append(position)

    def read():
        nonlocal position
        i = position
        position += 1
        if i == 1:
            for target in (28, 29, 30):
                assert not worker.request(target)
        elif i == 2:
            assert not worker.request(34)
        elif i == move_at:
            assert not worker.request(35)
        reads.append(_gpu_frame(i))
        return reads[-1]

    worker._condition.wait = worker.close
    worker._decode(SimpleNamespace(read_next_frame=read, keyframe_times=times, seek_position=seek), video, 0)
    # Without a usable next boundary, recheck only if the target advances.
    assert queries == ([30, *expected_seeks] if boundary == 35 else [30, 34])
    assert seeks == expected_seeks
    assert claimed == [0, 35]
    assert [f.texture for f in reads] == sorted({f.texture for f in reads})
    for i, frame in worker._ready.items():
        assert i == frame.texture - 1
        frame.release()
    for frame in reads:
        frame.release.assert_called_once_with()


@pytest.mark.parametrize("state", ["late", "loop", "single", "switched", "closed"])
def test_keyframe_query_requires_a_live_delayed_playhead(manual_worker, tmp_path, state):
    video = VideoAtlasDefinition(tmp_path / "movie.mp4", "av1", frame_count=100, fps=10)
    worker = manual_worker(video, notify=lambda p: p.request(p.target))
    position = 0
    calls, seeks, reads = [], [], []

    def seek(timestamp):
        nonlocal position
        position = timestamp // 1_000_000
        seeks.append(position)

    def times(timestamp):
        calls.append(timestamp)
        if state == "switched":
            worker.switch(replace(video, path=tmp_path / "other.mp4"), 5, "auto", None)
        if state == "closed":
            worker.close()
        return None  # Optional source service unavailable.

    def read():
        nonlocal position
        i = position
        position += 1
        if i == 1:
            for t in ([30] if state == "single" else [28, 29, 30]):
                worker.request(t, loop=(0, 100) if state == "loop" else None)
        reads.append(i)
        return _gpu_frame(i)

    worker._condition.wait = worker.close
    worker._decode(SimpleNamespace(read_next_frame=read, keyframe_times=times, seek_position=seek), video, 0)
    assert calls == ([] if state in ("loop", "single") else [30_000_000])
    if state in ("switched", "closed"):
        assert seeks == [] and reads == [0, 1] and not worker._ready
    else:
        assert seeks == [30] and reads == [0, 1, 30, 31, 32, 33, 34]


def test_keyframe_recovery_before_the_first_gpu_claim(manual_worker, tmp_path):
    video = VideoAtlasDefinition(tmp_path / "movie.mp4", "av1", frame_count=100, fps=10)
    worker = manual_worker(video)
    reads = []
    times = Mock(return_value=(0, 60_000_000))
    seek = Mock()

    def read():
        i = len(reads)
        if i == 0:
            # The opening row can already be visible through the WebP fallback.
            for target in (33, 34, 35):
                assert not worker.request(target)
        reads.append(i)
        return _gpu_frame(i)

    worker._condition.wait = worker.close
    worker._decode(SimpleNamespace(read_next_frame=read, keyframe_times=times, seek_position=seek), video, 0)
    times.assert_called_once_with(35_000_000)
    seek.assert_not_called()
    assert reads == list(range(40))
    assert tuple(worker._ready) == (35, 36, 37, 38, 39)


@pytest.mark.parametrize(("hr", "vt", "earlier", "later_vt", "expected"), [
    (0, 20, 20, 20, (20, 60)),
    (0, 20, 0, 20, (0, 60)),
    (0, 20, 20, 0, (20, -1)),
    (-1, 20, 20, 20, None),
    (0, 3, 20, 20, None),
    (0, 20, -1, 20, None),
    (0, 20, 40, 20, None),
])
def test_mf_keyframe_service_validates_times_and_releases_outputs(
    monkeypatch, hr, vt, earlier, later_vt, expected,
):
    reader = object.__new__(mf.MFVideoAtlasReader)
    reader._owner_thread = get_ident()
    reader._reader = mf.PTR(12)
    reader._seek_info_unavailable = False
    events = []

    def get_service(slot, types, stream, service, iid, out, *, label):
        assert slot == 11 and stream == 0xFFFFFFFF
        assert bytes(service._obj) == bytes(mf._SCRUBBING_SERVICE)
        assert bytes(iid._obj) == bytes(mf._IMF_SEEK_INFO)
        out._obj.value = 42

    def nearest(info, slot, restype, types, units, point, previous, following):
        assert slot == 3 and info.value == 42 and bytes(units._obj) == bytes(mf.GUID())
        assert point._obj.vt == 20 and point._obj.value.signed_64 == 30
        previous._obj.vt = vt
        previous._obj.value.signed_64 = earlier
        following._obj.vt = later_vt
        following._obj.value.signed_64 = 60
        return hr

    reader._call = get_service
    monkeypatch.setattr(mf, "com_call", nearest)
    monkeypatch.setattr(mf, "_variant_clear", lambda: lambda p: events.append(("clear", p._obj.vt)))
    monkeypatch.setattr(mf, "release", lambda info: events.append(("release", info.value)))
    assert reader.keyframe_times(30) == expected
    assert events == [("clear", vt), ("clear", later_vt), ("release", 42)]


def test_mf_missing_keyframe_service_only_probed_once_and_still_checks_owner():
    reader = object.__new__(mf.MFVideoAtlasReader)
    reader._owner_thread = get_ident()
    reader._reader = mf.PTR(12)
    reader._seek_info_unavailable = False
    reader._call = Mock(side_effect=OSError("unsupported service"))
    assert reader.keyframe_times(30) is None
    assert reader.keyframe_times(60) is None
    reader._call.assert_called_once()
    reader._owner_thread = -1
    with pytest.raises(HardwareVideoFallbackError, match="opening thread"):
        reader.keyframe_times(60)


@pytest.mark.parametrize("change", ["replay", "loop", "forward"])
def test_pending_keyframe_query_rechecks_replay_and_loop(manual_worker, tmp_path, change):
    video = VideoAtlasDefinition(tmp_path / "movie.mp4", "av1", frame_count=100, fps=10)
    worker = manual_worker(video, notify=lambda p: p.request(p.target))
    position = 0
    queries, reads, seeks = [], [], []

    def query(timestamp):
        queries.append(timestamp)
        if change == "loop":
            worker.request(2, loop=(2, 12))
        elif change == "replay":
            assert worker.switch(video, 2, "auto", None)
        else:
            worker.request(31)
        return 30_000_000, 60_000_000

    def seek(timestamp):
        nonlocal position
        position = timestamp // 1_000_000
        seeks.append(position)

    def read():
        nonlocal position
        i = position
        position += 1
        assert len(reads) < 16
        if i == 1 and not queries:
            for target in (28, 29, 30):
                assert not worker.request(target)
        reads.append(i)
        return _gpu_frame(i)

    worker._condition.wait = worker.close
    worker._decode(SimpleNamespace(read_next_frame=read, keyframe_times=query, seek_position=seek,
                                   seek_start=lambda: seek(0)), video, 0)
    assert queries == [30_000_000]
    if change == "forward":
        assert seeks == [30] and reads == [0, 1, 30, 31, 32, 33, 34, 35]
    else:
        assert seeks == [] and reads == list(range(7))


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


@pytest.mark.parametrize("video, codecs, dcomp, expected", [
    (False, {"av1_8"}, True, 0),
    (True, set(), True, 0),
    (True, {"av1_8"}, False, 0),
    (True, {"av1_8"}, True, 1),
])
def test_video_bytecode_warmup_uses_only_existing_capability_worker(monkeypatch, video, codecs, dcomp, expected):
    from shiyi_desktop_pet import _video_shader as shader
    from shiyi_desktop_pet import hardware_capabilities as hw

    thread = Mock()
    compile_code = Mock(side_effect=OSError("compiler unavailable"))
    probe = Mock(return_value=SimpleNamespace(hw_codecs=codecs, dcomp_available=dcomp))
    monkeypatch.setattr(hw.sys, "platform", "win32")
    monkeypatch.setattr(hw, "_prewarm_started", False)
    monkeypatch.setattr(hw, "_video_prewarm_started", False)
    monkeypatch.setattr(hw, "_default_profile", None)
    monkeypatch.setattr(hw, "probe_hardware_capabilities", probe)
    monkeypatch.setattr(hw, "Thread", thread)
    monkeypatch.setattr(shader, "video_shader_bytecode", compile_code)

    hw.prewarm_hardware_capabilities(video=video)
    hw.prewarm_hardware_capabilities(video=video)
    thread.assert_called_once()
    thread.return_value.start.assert_called_once_with()
    compile_code.assert_not_called()
    thread.call_args.kwargs["target"]()
    probe.assert_called_once_with()
    assert compile_code.call_count == expected


def test_webp_only_window_skips_video_warmup_until_auto_is_selected(qtbot, tmp_path, monkeypatch):
    warm = Mock()
    monkeypatch.setattr(pet_window, "prewarm_hardware_capabilities", warm)
    catalog = AnimationCatalog.load_definition(_video_pet(tmp_path))
    window = PetWindow(catalog, enable_dcomp=True, video_decode_mode="webp_only")
    qtbot.addWidget(window)
    window.set_catalog(catalog)
    warm.assert_called_once_with(video=False)
    assert window._video_decode_mode == "webp_only"
    warm.reset_mock()
    window.set_video_decode_mode("auto")
    window.set_video_decode_mode("auto")
    warm.assert_called_once_with(video=True)


def test_first_video_pet_can_warm_shaders_after_a_cached_raster_probe(monkeypatch):
    from shiyi_desktop_pet import _video_shader as shader

    profile = SimpleNamespace(hw_codecs={"av1_10"}, dcomp_available=True)
    thread = Mock()
    compile_code = Mock()
    monkeypatch.setattr(hw.sys, "platform", "win32")
    monkeypatch.setattr(hw, "_prewarm_started", True)
    monkeypatch.setattr(hw, "_video_prewarm_started", False)
    monkeypatch.setattr(hw, "_default_profile", profile)
    monkeypatch.setattr(hw, "Thread", thread)
    monkeypatch.setattr(shader, "video_shader_bytecode", compile_code)
    hw.prewarm_hardware_capabilities()
    thread.assert_not_called()
    hw.prewarm_hardware_capabilities(video=True)
    hw.prewarm_hardware_capabilities(video=True)
    thread.assert_called_once()
    compile_code.assert_not_called()
    thread.call_args.kwargs["target"]()
    compile_code.assert_called_once_with()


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
        assert shader.video_shader_bytecode() == (b"a\0bc", b"a\0bc")
        assert not creates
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


def test_optional_d3d11_entry_points_fall_back_independently(monkeypatch):
    from shiyi_desktop_pet import _video_native as native

    older = SimpleNamespace(dc_draw_video_v1=Mock())
    monkeypatch.setattr(native, "_d3d11_helpers", lambda: older)
    assert native.d3d11_function("dc_texture_desc_v1", native.PTR) is None
    assert native.d3d11_function("dc_release_frame_v1", native.PTR, native.PTR, restype=None) is None
    assert native.d3d11_function("dc_draw_video_v1", restype=None) is older.dc_draw_video_v1
    monkeypatch.setattr(native, "_d3d11_helpers", Mock(side_effect=OSError("unavailable")))
    assert native.d3d11_function("dc_draw_video_v1") is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows COM calling convention")
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("kind", ["nv12", "p010", "other", "no_device", "format", "slice", "height"])
def test_video_texture_check_preserves_validation_and_device_ownership(monkeypatch, native, kind):
    from shiyi_desktop_pet import _video_shader as shader
    from shiyi_desktop_pet._video_native import PPTR, PTR, UINT

    if not native:
        monkeypatch.setattr(shader, "_native_desc", None)
    elif shader._native_desc is None:
        pytest.skip("Optional D3D11 texture helper not built")

    events = []

    @ctypes.WINFUNCTYPE(UINT, PTR)
    def release(address):
        events.append(("release", address))
        return 1

    devices = (PTR * 3)(None, None, ctypes.cast(release, PTR).value)
    device, other = PTR(ctypes.addressof(devices)), PTR(ctypes.addressof(devices))
    owner = {"other": ctypes.addressof(other), "no_device": None}.get(kind, ctypes.addressof(device))

    @ctypes.WINFUNCTYPE(None, PTR, PPTR)
    def get_device(address, out):
        events.append(("device", address))
        out[0] = owner

    @ctypes.WINFUNCTYPE(None, PTR, ctypes.POINTER(shader._TextureDesc))
    def get_desc(address, out):
        events.append(("desc", address))
        desc = out.contents
        desc.width, desc.height, desc.array_size, desc.mip_levels = 32, 48, 3, 1
        desc.sample.Count = 1
        desc.format = shader._DXGI_FORMAT_P010 if kind in ("p010", "format") else shader._DXGI_FORMAT_NV12

    table = (PTR * 11)()
    table[3] = ctypes.cast(get_device, PTR).value
    table[10] = ctypes.cast(get_desc, PTR).value
    texture = PTR(ctypes.addressof(table))
    address = ctypes.addressof(texture)
    instance = object.__new__(shader._VideoShader)
    instance._device = PTR(ctypes.addressof(device))
    instance._ensure_texture = lambda *args: events.append(("texture", args))
    instance._render_target = lambda target: target
    instance._draw = lambda source, index, *args: events.append(("draw", (source.value, index)))

    def render():
        instance.render(
            PTR(address), 3 if kind == "slice" else 2, PTR(), (32, 25 if kind == "height" else 24), (32, 24),
            is_p010=kind == "p010", full_range=True, mirror=False, alpha_floor=0.0, opacity=1.0,
        )

    expected = [("device", address)]
    if owner:
        expected.append(("release", owner))
    if kind not in ("no_device", "other"):
        expected.append(("desc", address))
    if kind in ("p010", "nv12"):
        render()
        expected.extend([("texture", (32, 48, kind == "p010")), ("draw", (address, 2))])
    else:
        with pytest.raises(ValueError, match={
            "other": "different D3D11 device", "no_device": "different D3D11 device",
            "format": "texture format", "slice": "subresource", "height": "exceeds",
        }[kind]):
            render()
    assert events == expected


def test_video_draw_batches_only_the_validated_draw_and_passes_borrowed_resources(monkeypatch):
    from shiyi_desktop_pet import _video_shader as shader

    instance = object.__new__(shader._VideoShader)
    for i, attr in enumerate(("_context", "_texture", "_params", "_vs", "_ps", "_sampler", "_luma", "_chroma"), 1):
        setattr(instance, attr, ctypes.c_void_p(i))
    source, rtv = ctypes.c_void_p(9), ctypes.c_void_p(10)
    params = shader._ShaderParams(1, 0.5, 0.5, 1, 0, 0.006, 0.8, 1)
    draw, single = Mock(), Mock()
    monkeypatch.setattr(shader, "_native_draw", draw)
    monkeypatch.setattr(shader, "_com_call", single)
    instance._draw(source, 3, rtv, params, (1080, 640))
    draw.assert_called_once()
    args = draw.call_args.args
    assert args[:6] == (instance._context, source, 3, rtv, instance._texture, instance._params)
    assert args[6]._obj is params
    assert args[7:] == (instance._vs, instance._ps, instance._sampler, instance._luma, instance._chroma, 1080, 640)
    single.assert_not_called()

    monkeypatch.setattr(shader, "_native_draw", None)
    instance._draw(source, 3, rtv, params, (1080, 640))
    draw.assert_called_once()
    assert [call.args[1] for call in single.call_args_list] == [
        46, 48, 44, 17, 24, 33, 35, 11, 9, 8, 10, 16, 13,  # set up and draw
        33, 8, 10, 16, 9, 11,  # unbind before resize or another slice copy
    ]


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
