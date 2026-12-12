from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtGui import QImage

from shiyi_desktop_pet import async_preloader
from shiyi_desktop_pet.async_preloader import AsyncAtlasPreloader, PreloadCancelled
from shiyi_desktop_pet.models import RenderedFrame
from shiyi_desktop_pet.render_resources import PackRevision, SharedRenderResources


def _revision(tmp_path, epoch=1):
    return PackRevision(tmp_path / "pet.json", "standard", "fixture", epoch)


def _image():
    image = QImage(4, 2, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0xFF663322)
    return image


def _frame(identity):
    image = _image()
    return RenderedFrame(image, image, image.rect(), QPoint(), identity)


@pytest.mark.parametrize(("cpus", "expected"), [(1, 1), (4, 2), (8, 3), (12, 4), (16, 5), (32, 5)])
def test_strip_worker_default_and_configured_sixth_worker(monkeypatch, cpus, expected):
    monkeypatch.setattr(async_preloader, "_usable_logical_cpus", lambda: cpus)
    monkeypatch.delenv("DESKTOP_COMPANION_STRIP_WORKERS", raising=False)
    assert async_preloader._strip_worker_count() == expected
    monkeypatch.setenv("DESKTOP_COMPANION_STRIP_WORKERS", "6")
    assert async_preloader._strip_worker_count() == 6
    monkeypatch.setenv("DESKTOP_COMPANION_STRIP_WORKERS", "7")
    assert async_preloader._strip_worker_count() == expected


def test_parallel_opening_requires_every_cell_and_keeps_runway_pinned(qtbot, tmp_path):
    resources = SharedRenderResources(surface_cache_bytes=1024, decode_budget_bytes=256, strip_workers=4)
    session = resources.open_session("spell", _revision(tmp_path))
    preloader = AsyncAtlasPreloader(decode_session=session)
    cache = session.surface_cache
    results = []
    preloader.preloadFinished.connect(lambda *args: results.append(args))
    entered = [Event() for _ in range(4)]
    release = [Event() for _ in range(4)]
    rows = [tuple(range(index * 6, index * 6 + 6)) for index in range(4)]

    def decode(row, is_current, publish, on_decoded):
        entered[row].set()
        assert release[row].wait(5)
        assert is_current()
        on_decoded()
        for identity in rows[row]:
            frame = _frame(identity)
            assert publish(identity, frame, frame.image)

    first = _frame(0)
    assert cache.put(0, 100, 1.0, first.image, frame=first)
    batches = [
        (index, lambda current, publish, decoded, row=index: decode(row, current, publish, decoded),
         {"frame_identities": cells, "decode_bytes": 64, "surface_bytes": 6 * 32})
        for index, cells in enumerate(rows)
    ]
    try:
        generation = preloader.request_opening_strip_batches(batches, "opening", 100, 1.0)
        assert all(event.wait(3) for event in entered)
        assert resources.metrics()["active_strip_rows"] == 4
        assert resources.metrics()["planned_surface_bytes"] == 24 * 32
        assert not results
        for event in release[:3]:
            event.set()
        qtbot.waitUntil(lambda: preloader.are_frames_cached(tuple(range(18)), 100, 1.0))
        assert not results
        release[3].set()
        qtbot.waitUntil(lambda: bool(results))
        assert results == [(generation, "opening", None)]
        assert preloader.are_frames_cached(tuple(range(24)), 100, 1.0)

        # All prepared rows still take a transaction, with immediate completion and no decodes.
        calls = []
        cached = [(row, lambda *_: calls.append(1), options) for row, _, options in batches]
        preloader.release_opening_reservation("opening")
        assert resources.metrics()["planned_surface_bytes"] == 0
        preloader.request_opening_strip_batches(cached, "already ready", 100, 1.0)
        assert results[-1] == (generation, "already ready", None)
        assert calls == []
    finally:
        for event in release:
            event.set()
        preloader.shutdown()
        resources.shutdown()
        resources.wait_for_workers()


def test_atomic_surface_reservation_borrows_unused_resident_headroom(tmp_path):
    resources = SharedRenderResources(surface_cache_bytes=128)
    revision = _revision(tmp_path)
    first = resources.open_session("first", revision)
    second = resources.open_session("second", revision)
    try:
        a, b = first.surface_cache, second.surface_cache
        idle = _frame("idle")
        assert a.put("idle", 100, 1.0, idle.image, frame=idle, resident=True)
        assert a.available_stream_bytes() == 22
        assert a.available_planning_bytes("opening") == 96
        assert a.reserve_stream_plan("opening", {"a": 32, "b": 32}, 100, 1.0)
        assert not b.reserve_stream_plan("opening", {"c": 32, "d": 32}, 100, 1.0)
        assert b.reserve_stream_plan("rolling", {"a": 32, "c": 32}, 100, 1.0)
        assert resources.metrics()["planned_surface_bytes"] == 96
        for key in ("a", "b", "c"):
            frame = _frame(key)
            assert a.put(key, 100, 1.0, frame.image, frame=frame)
        assert not b.put("outsider", 100, 1.0, _image())
        assert b.are_frames_cached((("a", 100, 1000, False), ("c", 100, 1000, False)))
        a.release_stream_plan("opening")
        assert b.put("outsider", 100, 1.0, _image())
        assert a.get("b", 100, 1.0) is None
        assert b.get("a", 100, 1.0) is not None
    finally:
        resources.shutdown()


def test_denied_opening_fans_out_no_rows_and_preserves_old_pose(qtbot, tmp_path):
    resources = SharedRenderResources(surface_cache_bytes=160)
    session = resources.open_session("pet", _revision(tmp_path))
    preloader = AsyncAtlasPreloader(decode_session=session)
    cache = session.surface_cache
    results = []
    preloader.preloadFinished.connect(lambda *args: results.append(args))
    idle = _frame("idle")
    calls = []
    try:
        assert cache.put("idle", 100, 1.0, idle.image, frame=idle, resident=True)
        assert cache.reserve_stream_plan("sibling", {"sibling pose": 32}, 100, 1.0)
        batches = [
            (index, lambda *_: calls.append(1), {"frame_identities": (index,), "surface_bytes": 32})
            for index in range(4)
        ]
        generation = preloader.request_opening_strip_batches(batches, "denied", 100, 1.0)
        assert len(results) == 1
        assert results[0][:2] == (generation, "denied")
        assert isinstance(results[0][2], PreloadCancelled)
        assert not preloader.has_opening_reservation("denied")
        assert not calls and resources.metrics()["peak_strip_rows"] == 0
        assert cache.get("idle", 100, 1.0) is idle.image
        assert resources.metrics()["planned_surface_bytes"] == 32
    finally:
        preloader.shutdown()
        resources.shutdown()


def test_shared_strip_admission_leaves_workers_free_for_eligible_jobs(qtbot, tmp_path):
    resources = SharedRenderResources(decode_budget_bytes=96, strip_workers=2)
    revision = _revision(tmp_path)
    preloaders = [AsyncAtlasPreloader(decode_session=resources.open_session(str(i), revision)) for i in range(3)]
    opening, expensive, cheap, release_opening, release_cheap = (Event() for _ in range(5))

    def hold(event, release):
        event.set()
        assert release.wait(5)

    try:
        preloaders[0].request_opening_strip_batch(
            "opening", lambda *_: hold(opening, release_opening), "opening", 100, 1.0, decode_bytes=64,
        )
        assert opening.wait(3)
        preloaders[1].request_strip_batch(
            "decode later", lambda *_: expensive.set(), 100, 1.0, decode_bytes=64, urgent=True,
        )
        qtbot.waitUntil(lambda: resources.metrics()["queued_strip_rows"] == 1)
        assert resources.metrics()["active_strip_rows"] == 1 and not expensive.is_set()
        preloaders[2].request_strip_batch(
            "decode now", lambda *_: hold(cheap, release_cheap), 100, 1.0, decode_bytes=24,
        )
        assert cheap.wait(3)
        assert resources.metrics()["decode_bytes"] == 88
        assert resources.metrics()["peak_strip_rows"] == 2
        assert not expensive.is_set()
        release_opening.set()
        assert expensive.wait(3)
        release_cheap.set()
        qtbot.waitUntil(lambda: resources.metrics()["decode_bytes"] == 0)
    finally:
        release_opening.set()
        release_cheap.set()
        for preloader in preloaders:
            preloader.shutdown()
        resources.shutdown()
        resources.wait_for_workers()


@pytest.mark.parametrize("join_while_decoding", [False, True], ids=["leased", "in-flight"])
def test_transient_strip_promotes_only_for_reusable_subscriber(qtbot, tmp_path, join_while_decoding):
    resources = SharedRenderResources(surface_cache_bytes=1024, decode_budget_bytes=96)
    revision = _revision(tmp_path)
    producer = resources.open_session("transient", revision)
    subscriber = resources.open_session("reusable", revision)
    entered, finish_read, composed, finish_composition = (Event() for _ in range(4))
    image = _image()

    def decode():
        entered.set()
        assert finish_read.wait(5)
        return image

    def stream_row():
        with producer.processing():
            read = resources.read_image(
                revision, "row", 96, decode, keep_for_composition=True, cache_raw=False,
            )
            composed.set()
            assert finish_composition.wait(5)
            return read

    def reusable_read():
        with subscriber.processing():
            return resources.read_image(
                revision, "row", 96, lambda: pytest.fail("decoded twice"), keep_for_composition=True,
            )

    def reusable_subscribed():
        with resources._condition:
            return resources._inflight[revision, "row"].cache_raw

    try:
        with producer.processing():
            assert resources.read_image(revision, "single pass", 96, lambda: image,
                                        keep_for_composition=True, cache_raw=False) is image
            assert resources.metrics()["decode_bytes"] == 96
            assert resources.metrics()["raw_insertions"] == 0
        assert resources.metrics()["decode_bytes"] == 0

        with ThreadPoolExecutor(2) as workers:
            try:
                original = workers.submit(stream_row)
                assert entered.wait(3)
                if not join_while_decoding:
                    finish_read.set()
                    assert composed.wait(3)
                assert resources.raw_image(revision, "row") is None
                promoted = workers.submit(reusable_read)
                if join_while_decoding:
                    qtbot.waitUntil(reusable_subscribed)
                    finish_read.set()
                assert promoted.result(3) is image
                assert resources.raw_image(revision, "row") is image
                assert resources.metrics()["raw_insertions"] == 1
                assert resources.metrics()["decode_bytes"] == 96
            finally:
                finish_read.set()
                finish_composition.set()
            assert original.result(3) is image
        assert resources.metrics()["decode_bytes"] == 0
        producer.detach()
        assert resources.raw_image(revision, "row") is image
        subscriber.detach()
        assert resources.raw_image(revision, "row") is None
    finally:
        resources.shutdown()


def test_last_session_raw_retirement_rechecks_a_reopen_and_invalid_epochs_stay_dead(tmp_path):
    resources = SharedRenderResources(surface_cache_bytes=1024)
    revision = _revision(tmp_path)
    first = resources.open_session("first", revision)
    entered, release = Event(), Event()
    image = _image()

    def read():
        with first.processing():
            assert resources.read_image(revision, "row", 32, lambda: image, keep_for_composition=True) is image
            entered.set()
            assert release.wait(5)

    try:
        with ThreadPoolExecutor(1) as workers:
            pending = workers.submit(read)
            try:
                assert entered.wait(3)
                assert first.detach() is not None
                reopened = resources.open_session("second", revision)
                release.set()
                pending.result(3)
                assert resources.raw_image(revision, "row") is image
                reopened.detach()
                assert resources.raw_image(revision, "row") is None
                assert resources.metrics()["raw_owners"] == 0
            finally:
                release.set()

        resources.invalidate_revision(revision)
        for epoch in range(2, 100):
            fresh = _revision(tmp_path, epoch)
            resources.open_session("next", fresh).detach()
            resources.invalidate_revision(fresh)
        assert resources.metrics()["live_revisions"] == 0
        assert not resources.is_valid(revision)
        with pytest.raises(PreloadCancelled):
            resources.open_session("old", revision)
        with pytest.raises(PreloadCancelled):
            resources.read_image(revision, "row", 32, lambda: pytest.fail("read retired revision"))
    finally:
        resources.shutdown()


def test_retired_read_cannot_promote_when_it_finishes(tmp_path):
    resources = SharedRenderResources(surface_cache_bytes=1024)
    revision = _revision(tmp_path)
    session = resources.open_session("pet", revision)
    entered, release = Event(), Event()

    def decode():
        entered.set()
        assert release.wait(5)
        return _image()

    def read():
        with session.processing():
            return resources.read_image(revision, "raw", 32, decode, keep_for_composition=True)

    try:
        with ThreadPoolExecutor(1) as workers:
            pending = workers.submit(read)
            try:
                assert entered.wait(3)
                drained = resources.invalidate_revision(revision)
                assert drained is not None and not drained.is_set()
                assert resources.metrics()["live_revisions"] == 0
            finally:
                release.set()
            pending.result(3)
        assert drained.is_set()
        assert not resources.raw_image_cached(revision, "raw")
        assert resources.metrics()["raw_insertions"] == 0
        assert resources.metrics()["inflight_reads"] == 0
    finally:
        resources.shutdown()


def test_eviction_disposes_pixels_outside_cache_and_preloader_locks(qtbot, tmp_path):
    resources = SharedRenderResources(surface_cache_bytes=32, strip_workers=1)
    session = resources.open_session("pet", _revision(tmp_path))
    preloader = AsyncAtlasPreloader(decode_session=session)
    observations = []

    class Victim:
        def cacheKey(self):
            return 99

        def sizeInBytes(self):
            return 32

        def __del__(self):
            def witness():
                locks = (resources.surface_cache._lock, preloader._condition,
                         session.surface_cache._lock, resources._condition)
                available = []
                for lock in locks:
                    acquired = lock.acquire(timeout=0.2)
                    available.append(acquired)
                    if acquired:
                        lock.release()
                observations.append(available)

            thread = Thread(target=witness)
            thread.start()
            thread.join(timeout=2)

    try:
        assert session.surface_cache.put("victim", 100, 1.0, Victim())
        output = _frame("ready")
        preloader.request_strip_batch(
            "replace", lambda _, publish, decoded: (decoded(), publish("ready", output, output.image)),
            100, 1.0, stream_publish=True, decoded_callback=True, frame_identities=("ready",),
        )
        qtbot.waitUntil(lambda: bool(observations))
        assert observations == [[True, True, True, True]]
        assert preloader.are_frames_cached(("ready",), 100, 1.0)
    finally:
        preloader.shutdown()
        resources.shutdown()
        resources.wait_for_workers()


@pytest.mark.parametrize("prior_resident", [False, True])
def test_v10_promotions_must_leave_the_entire_sibling_reservation_publishable(tmp_path, prior_resident):
    resources = SharedRenderResources(surface_cache_bytes=128)
    revision = _revision(tmp_path)
    first = resources.open_session("first", revision)
    second = resources.open_session("second", revision)
    a, b = first.surface_cache, second.surface_cache
    try:
        if prior_resident:
            pose = _frame("idle")
            assert a.put("idle", 100, 1.0, pose.image, frame=pose, resident=True)
        pixels = QImage(8, 2, QImage.Format.Format_ARGB32_Premultiplied)
        large = RenderedFrame(pixels, pixels, pixels.rect(), QPoint(), "large")
        assert a.put("large", 100, 1.0, pixels, frame=large)
        assert b.reserve_stream_plan("opening", {i: 32 for i in range(3)}, 100, 1.0)
        key = ("large", 100, 1000, False)
        assert a.get_ready(key, resident=True, priority=10)[0] is large
        assert resources.surface_cache.resident_bytes == (32 if prior_resident else 0)

        def publish(i):
            frame = _frame(i)
            return b.put(i, 100, 1.0, frame.image, frame=frame)

        with ThreadPoolExecutor(max_workers=3) as pool:
            assert all(pool.map(publish, range(3)))
        assert b.are_frames_cached(tuple((i, 100, 1000, False) for i in range(3)))
        assert resources.surface_cache.bytes_used <= 128
        if prior_resident:
            assert a.get("idle", 100, 1.0) is pose.image
        b.release_stream_plan("opening")
        assert a.put("large", 100, 1.0, pixels, frame=large)
        assert a.get_ready(key, resident=True, priority=10)[0] is large
        assert resources.surface_cache.resident_bytes == 64
    finally:
        resources.shutdown()


def test_v10_shared_planned_promotion_and_mask_replacement_are_atomic(tmp_path):
    resources = SharedRenderResources(surface_cache_bytes=128)
    revision = _revision(tmp_path)
    a = resources.open_session("first", revision).surface_cache
    b = resources.open_session("second", revision).surface_cache
    try:
        assert a.reserve_stream_plan("a", {"one": 16}, 100, 1.0)
        assert b.reserve_stream_plan("b", {"one": 32, "two": 96}, 100, 1.0)
        assert resources.metrics()["planned_surface_bytes"] == 128
        frame = _frame("one")
        key = ("one", 100, 1000, False)
        assert a.put("one", 100, 1.0, frame.image, frame=frame)
        assert b.get_ready(key, resident=True)[0] is frame
        assert resources.surface_cache.resident_bytes == 32
        mask = _image()
        assert not b.put("one", 100, 1.0, frame.image, frame=frame, mask=mask)
        assert a.get_ready(key) == (frame, frame.image, None)
        b.clear()
        assert resources.metrics()["planned_surface_bytes"] == 16
        assert a.put("one", 100, 1.0, frame.image, frame=frame, mask=mask)
        assert a.get_ready(key)[2] is mask
        a.clear()
        assert resources.metrics()["planned_surface_bytes"] == resources.surface_cache.bytes_used == 0
    finally:
        resources.shutdown()



def test_v15_reused_and_already_ready_frames_survive_1000_queued_evictions(qtbot, tmp_path):
    from PySide6.QtCore import QCoreApplication, QEvent, Qt

    shared = SharedRenderResources(surface_cache_bytes=32)
    revision = _revision(tmp_path)
    session = shared.open_session("viewer", revision)
    sibling = shared.open_session("sibling", revision)
    loader = AsyncAtlasPreloader(decode_session=session)
    frame = _frame("exact")
    received = []
    loader.frameReady.connect(lambda *args: received.append(args), Qt.ConnectionType.QueuedConnection)
    try:
        loader.retarget(100, 1.0)
        key = ("exact", 100, 1000, False)
        for i in range(1000):
            ticket = object()
            if i % 2:
                loader.watch_frame("exact", 100, 1.0, retain_for=ticket)
            assert sibling.surface_cache.put("exact", 100, 1.0, frame.image, frame=frame)
            if i % 2:
                job = loader._new_strip_job(
                    i, lambda: pytest.fail("shared result must be reused"), 100, 1.0,
                    resident=False, priority=0, tag=None, decode_bytes=32, surface_bytes=32,
                    frame_identities=("exact",), stream_publish=True, cap_to_native=False,
                )
                assert loader._reuse_shared_strip(job)
            else:
                loader.watch_frame("exact", 100, 1.0, retain_for=ticket)
            assert sibling.surface_cache.put("evict", 100, 1.0, _image())
            assert loader.surface_cache.get_ready(key) is None
            QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
            assert len(received) == i + 1
            assert loader.take_watched_frame(object(), key, cancel=True) is None
            assert loader.take_watched_frame(ticket, key)[0] is frame
            assert loader.take_watched_frame(ticket, key) is None
        qtbot.waitUntil(lambda: len(received) == 1000)
        assert received == [(loader.generation, key)] * 1000
    finally:
        loader.shutdown()
        shared.shutdown()
        shared.wait_for_workers()


@pytest.mark.parametrize("resident", [True, False])
def test_v10_preview_only_surface_cannot_consume_the_missing_frame_allowance(tmp_path, resident):
    resources = SharedRenderResources(surface_cache_bytes=128)
    session = resources.open_session("owner", _revision(tmp_path))
    cache = session.surface_cache
    try:
        preview = _image()
        assert preview.sizeInBytes() == 32
        assert cache.put("a", 100, 1.0, preview, resident=resident)
        assert not cache.reserve_stream_plan("opening", {"a": 96, "b": 96}, 100, 1.0)
        assert cache.get("a", 100, 1.0) is preview
        assert cache.reserve_stream_plan("opening", {"a": 96, "b": 32}, 100, 1.0)
        assert cache.available_planning_bytes("other") == 0
        assert not cache.reserve_stream_plan("other", {"c": 1}, 100, 1.0)
        second = _frame("b")
        assert cache.put("b", 100, 1.0, second.image, frame=second)
        pixels = QImage(12, 2, QImage.Format.Format_ARGB32_Premultiplied)
        frame = RenderedFrame(pixels, pixels, pixels.rect(), QPoint(), "a")
        assert cache.put("a", 100, 1.0, pixels, frame=frame)
        assert cache.get_ready(("a", 100, 1000, False))[0] is frame
        assert resources.surface_cache.bytes_used == 128
    finally:
        resources.shutdown()
