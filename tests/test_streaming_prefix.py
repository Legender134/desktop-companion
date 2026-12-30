"""Opening, cache pressure and native-worker contracts for UHD streaming."""

from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage

from shiyi_desktop_pet import _animation_atlas, async_preloader
from shiyi_desktop_pet._qt_image_workers import image_operations
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.async_preloader import surface_sizes
from shiyi_desktop_pet.pet_window import PetWindow
from shiyi_desktop_pet.render_resources import SharedRenderResources
from test_app import strip_app
from test_stage3a_playback import wide_playback
from test_stage3a_streaming import _frame, _revision


@pytest.fixture(params=(1.0, 1.75, 2.0))
def opening_app(request, monkeypatch):
    # Open the fixture only after choosing the monitor. Cache seeding, the
    # live window and the pre-show warmup must all use the same scale.
    dpr = request.param
    monkeypatch.setattr(DesktopPetApplication, "_placement_dpr", lambda self, placement: dpr)
    monkeypatch.setattr(PetWindow, "devicePixelRatioF", lambda self: dpr)
    return request.getfixturevalue("strip_app"), dpr


@pytest.mark.parametrize("ready_count", [1, 8])
def test_uhd_mirrored_opening_adopts_pinned_jobs_and_keeps_idle(opening_app, qtbot, monkeypatch, ready_count):
    app, dpr = opening_app
    pet = app.primary_instance
    clock = [1000]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    app.start()
    pet.animation_timer.stop()
    catalog = pet.catalog
    monkeypatch.setattr(catalog, "pack_tier", "uhd")
    monkeypatch.setattr(catalog, "prefers_resident_surfaces", lambda *_a, **_kw: False)
    first_row = catalog.decode_strip_batch("walkRight", "character", 1, 100, dpr, use_canonical_mirror=True)
    for key, frame, image in first_row[:ready_count]:
        assert pet._preloader.surface_cache.put(key, 100, dpr, image, frame=frame)
    reads = []
    started = {row: Event() for row in (1, 2)}
    release = Event()
    decode = catalog._atlas_cache.decode_strip_transient

    def wait_for_opening(atlas, row):
        if row in started:
            reads.append(row)
            started[row].set()
            assert release.wait(5)
        return decode(atlas, row)

    monkeypatch.setattr(catalog._atlas_cache, "decode_strip_transient", wait_for_opening)
    previous = pet.window.current_frame.identity
    try:
        pet._warm_click_prefix("walkRight")
        assert started[2].wait(3)
        if ready_count == 1:
            assert started[1].wait(3)
        pet.trigger_action("walkLeft")
        pet._cancel_click_prefix()
        pending = pet._pending_transaction
        assert pending is not None and pending.grouped and not pending.wide
        assert pet._preloader.has_opening_reservation(pending)
        assert pet.animation_timer.isActive()
        clock[0] += 42
        pet._animation_tick(surface_arrived=True)
        assert pet.window.current_frame.identity != previous
        assert pet.window.current_frame.identity[1] == pet.timeline.action == "rest"
        assert pet._pending_transaction is pending
    finally:
        release.set()
    qtbot.waitUntil(lambda: pet.timeline.action == "walkLeft")
    assert pet.window.current_frame.mirrored
    assert pet.timeline.started_ms == 1042
    assert sorted(reads) == ([1, 2] if ready_count == 1 else [2])
    keys = tuple(catalog.strip_surface_key("walkRight", i) for i in range(16))
    assert pet._preloader.are_frames_cached(keys, 100, dpr)
    qtbot.waitUntil(lambda: not pet._preloader.has_opening_reservation(pending))
    pet.window.hide()
    assert app.render_resources.metrics()["planned_surface_bytes"] == 0


def test_uhd_idle_prefix_residency_is_revocable_at_wide_handoff(opening_app, qtbot, monkeypatch):
    app, dpr = opening_app
    pet = app.primary_instance
    app.start()
    monkeypatch.setattr(pet.catalog, "pack_tier", "uhd")
    monkeypatch.setattr(pet.catalog, "prefers_resident_surfaces", lambda *_a, **_kw: False)
    pet.trigger_action("walkRight")
    qtbot.waitUntil(lambda: pet.timeline.action == "walkRight")
    pet.animation_timer.stop()
    qtbot.waitUntil(lambda: pet._opening_runway is None)
    cache = pet.host.render_resources.surface_cache
    pet._release_strip_plan()
    baseline = {key for key, entry in cache._resident.items() if entry.frame is not None}
    assert len(baseline) >= 16
    pet._protect_wide_return("rest", 100, dpr, "full")
    assert 0 < len(baseline.intersection(cache._resident)) < len(baseline)
    pet._restore_wide_residents()
    assert baseline.issubset(cache._resident) and cache.planned_stream_bytes == 0


def test_ready_pose_early_exit_before_webp_and_again_before_scale(strip_app, monkeypatch):
    catalog = strip_app.catalog
    atlas = catalog._atlas_cache
    read = Mock(wraps=atlas.decode_strip_transient)
    scale = Mock(wraps=atlas.scale_strip_cell)
    monkeypatch.setattr(atlas, "decode_strip_transient", read)
    monkeypatch.setattr(atlas, "scale_strip_cell", scale)
    decode = catalog.decode_strip_batch
    args = "walkRight", "character", 1, 100, 1.0
    assert not decode(*args, is_current=lambda: False)
    assert not decode(*args, contains_ready_key=lambda _key: True)
    read.assert_not_called()
    ready = {catalog.strip_surface_key("walkRight", i) for i in range(7)}
    frames = decode(*args, use_canonical_mirror=True, contains_ready_key=ready.__contains__)
    assert [item[0] for item in frames] == [catalog.strip_surface_key("walkRight", 7)]
    assert read.call_count == scale.call_count == 1


def test_latency_class_and_stagger_are_independent_of_other_sizes(wide_playback):
    pet, _ = wide_playback
    loader = pet._preloader
    options = [
        pet._strip_row_request(action, atlas, 0, 0, scale, 1.0, "full", resident=False)[2]
        for action, atlas, scale in (("rest", "character", 100), ("spellA", "spellA", 100),
                                     ("spellA", "spellA", 150))
    ]
    assert all(not option["stagger_decode"] for option in options)
    ordinary, wide, resized = (option["latency_class"] for option in options)
    with loader._condition:
        loader._latency_classes[ordinary] = [900] * 10
        loader._latency_classes[resized] = [500] * 10
    assert loader.strip_horizon_rows(100, latency_class=ordinary) == 8
    assert loader.strip_horizon_rows(100, latency_class=wide) == 6
    assert loader.strip_horizon_rows(100, latency_class=resized) == 7


def test_native_wide_cap_agrees_for_planning_cache_opening_and_logical_size(wide_playback, qtbot, monkeypatch):
    pet, _ = wide_playback
    catalog = pet.catalog
    pet.scale_percent = 200
    monkeypatch.setattr(pet.window, "devicePixelRatioF", lambda: 1.75)
    assert pet._target_surface_parameters("spellA") == (200, 1750, True, "full")
    assert catalog.strip_surface_bytes("spellA", 200, 1.75) == 24 * 16 * 4 * 6
    assert not catalog.caps_strip_surface("spellA", 100, 1.75)
    pet.trigger_action("spellA")
    qtbot.waitUntil(lambda: pet.timeline.action == "spellA")
    frame = pet.window.current_frame
    assert surface_sizes(frame, 200, 1.75, cap_to_native=True) == (24, 16, 24, 16)
    assert pet.window._scaled_image.size().toTuple() == (24, 16)
    assert pet._preloader.are_frames_cached(
        [catalog.strip_surface_key("spellA", i) for i in range(24)], 200, 1.75, cap_to_native=True,
    )


@pytest.mark.parametrize("interrupt", [False, True])
def test_partial_horizon_retries_only_for_current_generation(wide_playback, qtbot, monkeypatch, interrupt):
    pet, _ = wide_playback
    cache = pet._preloader.surface_cache
    reserve = cache.reserve_stream_plan
    row_limits = [7]
    attempts = []

    def partial(slot, plan, *args, **kwargs):
        attempts.append(len(plan))
        return len(plan) <= row_limits[0] and reserve(slot, plan, *args, **kwargs)

    monkeypatch.setattr(cache, "reserve_stream_plan", partial)
    monkeypatch.setattr(pet, "_request_strip_row", lambda *args, **kwargs: True)
    pet._set_strip_context("spellA", None)
    pet._defer_strip_refill(("partial",), "spellA", 0, 100, 1.0, "full", overlay=None, loop=False, resident=False)
    pet._run_strip_refill()
    assert attempts[0] >= 30 and pet._strip_coverage is None
    assert cache.available_planning_bytes(object()) < cache.max_bytes
    first = tuple(attempts)
    row_limits[0] = 32
    if interrupt:
        pet._preloader.cancel()
    qtbot.waitUntil(lambda: pet._refill_pending is None)
    if interrupt:
        assert tuple(attempts) == first and pet._strip_coverage is None
    else:
        assert len(attempts) > len(first) and pet._strip_coverage == ("partial",)
    assert pet._queue_wide_horizon("spellA", 29, 100, 1.0, "full", False, False)


def test_resident_lending_preserves_shared_owner_and_outstanding_reservation(tmp_path):
    shared = SharedRenderResources(surface_cache_bytes=160)
    revision = _revision(tmp_path)
    first = shared.open_session("first", revision)
    second = shared.open_session("second", revision)
    a, b = first.surface_cache, second.surface_cache
    try:
        for key in ("shared", "tail", "current", "idle"):
            frame = _frame(key)
            assert a.put(key, 100, 1, frame.image, frame=frame, resident=key in {"shared", "tail"})
        assert b.get_ready(("shared", 100, 1000, False), resident=True)
        assert b.reserve_stream_plan("accepted", {i: 32 for i in range(3)}, 100, 1)
        lent = a.lend_resident_tail("prefix", [(key, 100, 1000, False) for key in ("current", "idle")])
        assert shared.surface_cache.resident_bytes == 32
        assert shared.surface_cache.planned_stream_bytes == 128
        for i in range(3):
            frame = _frame(i)
            assert b.put(i, 100, 1, frame.image, frame=frame)
        assert a.get("current", 100, 1) and b.get("shared", 100, 1)
        assert a.get("idle", 100, 1) is None
        a.restore_resident_tail("prefix", lent)
        first.detach()
        assert b.get("shared", 100, 1) and shared.surface_cache.resident_bytes == 32
        second.detach()
        assert not shared.surface_cache and not shared.surface_cache.planned_stream_bytes
    finally:
        shared.shutdown()


@pytest.mark.parametrize(("gib", "mib"), [(8, 448), (16, 896), (23, 896), (24, 1280), (32, 1280)])
def test_shared_and_standalone_memory_tiers_agree(monkeypatch, gib, mib):
    total = gib * 1024**3
    monkeypatch.setattr(async_preloader, "_system_memory_bytes", lambda: total)
    shared = SharedRenderResources(memory_bytes=total)
    override = SharedRenderResources(memory_bytes=total, surface_cache_bytes=1234)
    try:
        assert shared.surface_cache.max_bytes == async_preloader._default_surface_cache_bytes() == mib * 1024**2
        assert override.surface_cache.max_bytes == 1234
    finally:
        shared.shutdown()
        override.shutdown()


@pytest.mark.skipif(image_operations is None, reason="requires the verified Windows Qt bridge")
def test_padded_strip_has_bound_storage_and_same_size_crops_never_alias(monkeypatch):
    ops = image_operations
    source = QImage(30, 7, QImage.Format.Format_ARGB32)
    source.fill(QColor(40, 230, 17, 130))
    source.setPixelColor(29, 6, QColor(245, 14, 71, 91))
    padded = ops.padded_strip(source)
    assert padded == source.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    data = ops.strip_bits(padded)
    assert len(data) == data.obj.capacity() == 8 * padded.bytesPerLine()
    monkeypatch.setattr(_animation_atlas, "_MIB", 1)
    atlas = SimpleNamespace(cell_width=5, cell_height=7)
    original = ops.copy
    copy = Mock(wraps=original)
    monkeypatch.setattr(ops, "copy", copy)
    for col in range(6):
        expected = padded.copy(5 * col, 0, 5, 7).scaled(4, 5, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        result = _animation_atlas._AtlasCache.scale_strip_cell(padded, atlas, 0, col, 4, 5)
        assert result == expected
    copy.assert_not_called()
    independent = _animation_atlas._AtlasCache.scale_strip_cell(padded, atlas, 0, 5, 5, 7)
    copy.assert_called_once()
    shared = QImage(padded)
    padded.fill(Qt.GlobalColor.black)
    assert len(ops.strip_bits(padded)) == padded.sizeInBytes()
    del data, padded
    assert independent == shared.copy(25, 0, 5, 7)


def test_sparse_alpha_probe_never_rejects_one_visible_pixel():
    atlas = SimpleNamespace(cell_width=128, cell_height=128)
    data = bytearray(128 * 128 * 4)
    assert not _animation_atlas._has_visible_pixel(memoryview(data), 512, atlas, 0, 0, 4, 3)
    data[-1] = 1
    assert _animation_atlas._has_visible_pixel(memoryview(data), 512, atlas, 0, 0, 4, 3)


@pytest.mark.skipif(image_operations is None, reason="requires the verified Windows Qt bridge")
@pytest.mark.parametrize("room", [False, True])
def test_shared_webp_lease_preserves_padded_storage_or_uses_safe_fallback(strip_app, monkeypatch, room):
    pet = strip_app.primary_instance
    shared = pet.host.render_resources
    atlas = pet.catalog._atlas_cache
    monkeypatch.setattr(_animation_atlas, "_MIB", 1)
    raw = atlas.strip_decode_bytes("character", 1)
    scratch = 64 * (8 + 1) * 4
    monkeypatch.setattr(shared, "decode_budget_bytes", raw + (scratch if room else 0))
    with pet._render_session.processing():
        image = atlas.decode_for_scaling("character", 1)
        assert image.size().toTuple() == (64, 8)
        assert len(image_operations.strip_bits(image)) == (scratch if room else image.sizeInBytes())
        assert shared.metrics()["decode_bytes"] == (scratch if room else raw)
        cell = atlas.scale_strip_cell(image, atlas.definitions["character"], 0, 7, 4, 4)
        assert cell == image.copy(56, 0, 8, 8).scaled(4, 4, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    assert not shared.metrics()["decode_bytes"]


@pytest.mark.parametrize("capacity", [64, 127, 128, 192])
def test_conversion_scratch_is_charged_at_the_peak_and_never_waits(tmp_path, capacity):
    shared = SharedRenderResources(decode_budget_bytes=capacity)
    revision = _revision(tmp_path)
    session = shared.open_session("one", revision)

    def convert():
        assert shared.metrics()["decode_bytes"] == 64
        assert shared.try_reserve_strip_scratch(revision, "strip", 64) is (capacity >= 128)
        assert shared.metrics()["decode_bytes"] == (128 if capacity >= 128 else 64)
        assert not shared.try_reserve_strip_scratch(revision, "strip", capacity)
        result = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
        if capacity >= 128:
            result._strip_storage = memoryview(bytearray(64))
        return result

    try:
        with session.processing():
            shared.read_image(revision, "strip", 64, convert, keep_for_composition=True, cache_raw=False)
            assert shared.metrics()["decode_bytes"] == 64
        assert shared.metrics()["decode_bytes"] == 0
        assert not shared.try_reserve_strip_scratch(revision, "strip", 1)
    finally:
        shared.shutdown()


@pytest.mark.parametrize(("speed", "expected"), [(1.0, 3), (2.0, 1), (4.0, 0)])
def test_wide_deadline_recovery_only_skips_impossible_new_jobs(wide_playback, monkeypatch, speed, expected):
    pet, _ = wide_playback
    loader = pet._preloader
    action = "spellA"
    spec = pet.catalog.spec(action)
    key = pet._strip_latency_class(action, "spellA", 100, 1.0, False)
    duration = spec.frame_start_ms(6)
    monkeypatch.setattr(pet._playback, "speed_multiplier", lambda *_: speed)
    queued = []
    monkeypatch.setattr(pet, "_request_strip_row", lambda _action, _atlas, row, *a, **kw: queued.append(row))
    pet._set_strip_context(action, None)
    pet._strip_playhead = pet._playback_token, action, 0
    loader._latency_classes[key] = [3.5 * duration] * 5
    assert pet._queue_wide_horizon(action, 0, 100, 1.0, "full", False, False)
    assert queued == list(range(expected, 5))
    queued.clear()
    loader._latency_classes[key] = [duration / 2] * 5
    assert pet._queue_wide_horizon(action, 0, 100, 1.0, "full", False, False)
    assert queued == list(range(5))


def test_dcomp_activation_reuses_equivalent_idle_strip_warmed_before_show(opening_app, monkeypatch, qtbot):
    app, dpr = opening_app
    pet = app.primary_instance
    keys = [pet.catalog.strip_surface_key("rest", i) for i in range(8)]
    assert pet._preloader.are_frames_cached(keys, 100, dpr, cap_to_native=False)
    assert not pet.window.hardware_accelerated
    presenter = Mock(active=True, creation_hresult=0)

    def activate():
        pet.window._dcomp = presenter
        return True

    monkeypatch.setattr(pet.window, "_dcomp_eligible", lambda: True)
    monkeypatch.setattr(pet.window, "_ensure_dcomp", activate)
    read = Mock(wraps=pet.catalog._atlas_cache.decode_strip_transient)
    monkeypatch.setattr(pet.catalog._atlas_cache, "decode_strip_transient", read)
    app.start()
    pet.animation_timer.stop()
    qtbot.waitUntil(lambda: not pet._preloader.inflight_strip_bytes())
    assert pet.window.hardware_accelerated
    assert not pet._cap_to_native("rest")
    assert not pet.window._cap_to_native(pet.window.current_frame, 100, dpr)
    assert pet.window._cap_to_native(pet.window.current_frame, 200, 1.75)
    read.assert_not_called()
