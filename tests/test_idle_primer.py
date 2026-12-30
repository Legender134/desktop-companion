"""The optional GPU read-ahead must never advance, stall or outlive its parent."""

from contextlib import nullcontext
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from PySide6.QtGui import QImage

from shiyi_desktop_pet import _idle_primer as prep, _video_playback as playback
from shiyi_desktop_pet.models import VideoAtlasDefinition


class _Sample(SimpleNamespace):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True


def _pose(video):
    return SimpleNamespace(video=video, frame=SimpleNamespace(canonical_x_flipped=True), opacity=0.75)


def _target(video):
    return SimpleNamespace(
        video=video, size=(450, 325), first=296, spec=SimpleNamespace(frame_count=3, loops=None),
        _draw_lock=Lock(), write_cell=Mock(return_value=True),
    )


@pytest.mark.parametrize(
    "samples,expected",
    [
        ([294, 295, 296, 297, 298], 3),  # Seek to an earlier keyframe.
        ([296, 298, 299], 1),            # A skipped presentation timestamp.
        ([296, 296, 297], 1),            # A duplicate must never shift later cells.
        ([297, 298], 0),
        ([296, 297], 2),
    ],
)
def test_only_the_exact_contiguous_prefix_can_be_published(tmp_path, samples, expected):
    video = VideoAtlasDefinition(tmp_path / "forms.mp4", "av1", frame_count=600, color_range="limited")
    atlas = _target(video)
    worker = prep.IdlePrimer(None, None, _pose(video), atlas)
    reader, shader = Mock(), Mock()
    frames = [
        _Sample(
            texture=i, subresource_index=3, timestamp_100ns=round(i * 10_000_000 / video.fps),
            width=1024, height=2048, is_p010=True,
        ) for i in samples
    ]
    reader.read_next_frame.side_effect = frames + [None]
    locks = []
    shader.render.side_effect = lambda *a, **kw: locks.append(atlas._draw_lock.locked())
    worker._fill(reader, shader, 8, 9, 10)
    assert locks == [True] * expected and not atlas._draw_lock.locked()
    assert all(frame.closed for frame in frames[:reader.read_next_frame.call_count])
    reader.seek_position.assert_called_once_with(int(296 * 10_000_000 / video.fps))
    assert worker.written == expected
    assert atlas.write_cell.call_args_list == [call(9, 10, i) for i in range(expected)]
    assert shader.render.call_args_list == [
        call(i + 296, 3, 10, (1024, 1024), (450, 325), is_p010=True, full_range=False,
             mirror=True, alpha_floor=1.5 / 255, opacity=0.75, guard=8)
        for i in range(expected)
    ]


def test_render_error_releases_the_draw_lock_and_does_not_submit(tmp_path):
    video = VideoAtlasDefinition(tmp_path / "main.mp4", "av1")
    atlas = _target(video)
    worker = prep.IdlePrimer(None, None, _pose(video), atlas)
    reader, shader = Mock(), Mock()
    reader.read_next_frame.return_value = _Sample(
        texture=6, subresource_index=1, timestamp_100ns=round(296 * 10_000_000 / 60),
        width=1024, height=2048, is_p010=True,
    )
    shader.render.side_effect = OSError("unavailable")
    with pytest.raises(OSError, match="unavailable"):
        worker._fill(reader, shader, 8, 9, 10)
    assert shader.render.call_args.kwargs["guard"] == 8
    assert reader.read_next_frame.return_value.closed
    assert not worker.written and not atlas.write_cell.called
    assert not atlas._draw_lock.locked()


def test_retirement_cancels_read_ahead_and_keeps_the_device_until_it_exits(tmp_path, monkeypatch):
    main = tmp_path / "main.mp4"
    main.write_bytes(b"test")
    video = VideoAtlasDefinition(main, "av1", frame_count=600)
    streaming, reading, finish, released = (Event() for _ in range(4))

    def foreground(self, *args):
        with self._condition:
            streaming.set()
            self._condition.wait_for(lambda: self._closed, timeout=5)

    def prime(self, *args):
        reading.set()
        finish.wait(5)

    monkeypatch.setattr(playback, "retain_device", lambda device: device)
    monkeypatch.setattr(playback, "release", lambda device: released.set())
    monkeypatch.setattr(playback, "can_use_hardware_video", lambda *a, **kw: True)
    monkeypatch.setattr(playback, "MFVideoAtlasReader", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(playback.VideoPlayback, "_decode", foreground)
    monkeypatch.setattr(prep, "MFVideoAtlasReader", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(prep.IdlePrimer, "_prepare", prime)
    live = playback.VideoPlayback(video, 42, 296, "auto", None, Mock())
    try:
        assert streaming.wait(2)
        assert live.prime_idle(_pose(object()), _target(video)) is None
        worker = live.prime_idle(_pose(video), _target(video))
        assert reading.wait(2)
        assert live.prime_idle(_pose(video), _target(video)) is None
        live.close()
        assert worker._cancelled.is_set() and not released.is_set()
        assert not live.join(0)
    finally:
        finish.set()
        live.close()
        assert live.join(2)
    assert released.is_set() and live.finished and not worker.is_alive()
    assert worker._session is None and worker._atlas is None


@pytest.mark.parametrize("cancel", [False, True])
def test_pending_click_stops_before_pressure_and_waits_outside_the_draw_lock(tmp_path, cancel):
    video = VideoAtlasDefinition(tmp_path / "motion.mp4", "av1", frame_count=600)
    atlas = _target(video)
    atlas.spec = SimpleNamespace(frame_count=160, loops=1)
    atlas.preview = Mock()
    worker = prep.IdlePrimer(None, None, _pose(video), atlas)
    assert not worker.preview_ready
    prefix = 96
    reader, shader = Mock(), Mock()
    reader.read_next_frame.side_effect = [
        _Sample(texture=i, subresource_index=1, timestamp_100ns=round(i * 10_000_000 / video.fps),
                width=1024, height=2048, is_p010=False)
        for i in range(atlas.first, atlas.first + atlas.spec.frame_count)
    ]

    def pending(timeout):
        assert 0 < timeout <= 1 and not atlas._draw_lock.locked()
        assert worker.written == shader.render.call_count == reader.read_next_frame.call_count == prefix
        assert worker.preview_ready
        if cancel:
            worker.cancel()
            atlas.preview.set.assert_called_once_with()
        return True

    atlas.preview.wait.side_effect = pending
    worker._fill(reader, shader, 8, 9, 10)
    atlas.preview.wait.assert_called_once()
    count = prefix if cancel else atlas.spec.frame_count
    assert worker.written == reader.read_next_frame.call_count == count
    assert atlas.write_cell.call_args_list == [call(9, 10, i) for i in range(count)]


def test_strip_reader_fills_missed_indices_without_reordering_or_redecoding():
    image = QImage(7, 3, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    frame = SimpleNamespace(image=image, body_image=image, mirrored=False, canonical_x_flipped=False)
    ready = frame, image, None
    cache = SimpleNamespace(cached_frame=Mock(side_effect=[None, ready, ready, ready]))
    atlas = SimpleNamespace(
        spec=SimpleNamespace(cycle_ms=100), captured=set(), pending=0, _alpha={},
        alpha_mask=Mock(side_effect=["middle", "last", "first"]), write_strip=Mock(return_value=True),
    )
    worker = prep.StripPrimer(atlas, cache, ("a", "b", "c"), Mock())
    worker.run()
    assert not atlas.captured and atlas.pending == 0
    assert cache.cached_frame.call_args_list == [call("a"), call("b"), call("c"), call("a")]
    assert [args[2] for args, _ in atlas.write_strip.call_args_list] == [1, 2, 0]
    worker.publish(atlas)
    assert atlas.captured == {0, 1, 2} and atlas.pending == 3
    assert atlas._alpha == {0: "first", 1: "middle", 2: "last"}
    assert not worker._masks and worker._cache is None and worker._upload is None


def test_strip_reader_rejects_masked_mirrored_and_failed_uploads():
    image = object()
    normal = SimpleNamespace(image=image, body_image=image, mirrored=False, canonical_x_flipped=False)
    flipped = SimpleNamespace(image=image, body_image=image, mirrored=True, canonical_x_flipped=False)
    cache = SimpleNamespace(cached_frame=Mock(side_effect=[
        (normal, image, object()), (flipped, image, None), (normal, image, None),
    ]))
    atlas = SimpleNamespace(
        spec=SimpleNamespace(cycle_ms=100), captured=set(), pending=0, _alpha={},
        alpha_mask=Mock(), write_strip=Mock(return_value=False),
    )
    worker = prep.StripPrimer(atlas, cache, ("a", "b", "c"), Mock())
    worker.run()
    worker.publish(atlas)
    atlas.alpha_mask.assert_called_once_with(image)
    assert not atlas.captured and not atlas._alpha and atlas.pending == 0


@pytest.mark.parametrize("during_copy", [True, False])
def test_cancelled_strip_never_retains_or_publishes_old_masks(during_copy):
    image = object()
    frame = SimpleNamespace(image=image, body_image=image, mirrored=False, canonical_x_flipped=False)
    cache = SimpleNamespace(cached_frame=Mock(return_value=(frame, image, None)))
    copying, finish = Event(), Event()

    def copy(upload, frame_image, index):
        if index == 1:
            copying.set()
            return finish.wait(5)
        return True

    atlas = SimpleNamespace(
        spec=SimpleNamespace(cycle_ms=100), captured=set(), pending=0, _alpha={},
        alpha_mask=Mock(return_value=image), write_strip=copy,
    )
    worker = prep.StripPrimer(atlas, cache, ("a", "b"), Mock())
    worker.start()
    try:
        assert copying.wait(2)
        assert worker._masks == {0: image}
        if during_copy:
            worker.cancel()
    finally:
        finish.set()
        worker.join(2)
    assert not worker.is_alive()
    if not during_copy:
        assert worker._masks == {0: image, 1: image}
        worker.cancel()
    assert not worker._masks
    worker.publish(atlas)
    assert not atlas._alpha and not atlas.captured and atlas.pending == 0


@pytest.mark.parametrize("interrupt", ["never", "between_directions", "second_upload"])
def test_direction_pair_is_published_only_after_both_draws(tmp_path, interrupt):
    video = VideoAtlasDefinition(tmp_path / "movement.mp4", "av1", frame_count=600)
    atlas = _target(video)
    atlas.reverse_start = 5
    atlas.spec.loops = None
    pose = _pose(video)
    pose.frame.canonical_x_flipped = False
    job = prep.IdlePrimer(None, None, pose, atlas)
    reader, shader = Mock(), Mock()
    frames = [
        _Sample(
            texture=i, subresource_index=2, timestamp_100ns=round(i * 10_000_000 / video.fps),
            width=1024, height=2048, is_p010=True,
        ) for i in (296, 297, 298)
    ]
    reader.read_next_frame.side_effect = frames
    observed = []

    def upload(ctx, target, index):
        previous = shader.render.call_args
        observed.append((index, previous.args[0], previous.kwargs["mirror"]))
        assert not atlas._draw_lock.locked()
        if interrupt == "between_directions" and index == 1:
            job.cancel()
        return not (interrupt == "second_upload" and index == 6)

    atlas.write_cell.side_effect = upload
    job._fill(reader, shader, 8, 9, 10)
    expected = [(i + offset, i + 296, bool(offset)) for i in range(3) for offset in (0, 5)]
    assert observed == expected[:{"never": 6, "between_directions": 3, "second_upload": 4}[interrupt]]
    assert job.written == (3 if interrupt == "never" else 1)
    assert all(s.closed for s in frames[:reader.read_next_frame.call_count])


@pytest.mark.parametrize("complete,retired", [(True, False), (True, True), (False, False)])
def test_cancel_after_last_sample_keeps_only_a_complete_live_hit_map(tmp_path, complete, retired):
    video = VideoAtlasDefinition(tmp_path / "movement.mp4", "av1", frame_count=600)
    atlas = _target(video)
    worker = prep.IdlePrimer(None, None, _pose(video), atlas)
    worker.written = 3 if complete else 2
    mask = worker._movement_mask = object()
    atlas.retired, atlas.complete, atlas.mask = retired, complete, None
    atlas.captured, atlas.pending, atlas.prime_pending = set(), 0, False
    worker.cancel()
    worker.publish(atlas)
    assert atlas.mask is (mask if complete and not retired else None)
    assert atlas.captured == set(range(worker.written))
    assert atlas.prime_pending is (not complete)


@pytest.mark.parametrize("case", ["takeoff", "session", "policy", "visible", "new_priority", "close"])
def test_only_spare_movement_readers_can_survive_a_foreground_switch(monkeypatch, case):
    monkeypatch.setattr(playback, "retain_device", lambda device: device)
    monkeypatch.setattr(playback, "Thread", Mock())
    worker = Mock()
    worker.is_alive.return_value = True
    monkeypatch.setattr(prep, "IdlePrimer", Mock(return_value=worker))
    session, current, moving, transition = object(), object(), object(), object()
    live = playback.VideoPlayback(current, 42, 0, "auto", session, Mock())
    spare = case != "visible"
    source = moving if spare else current
    assert live.prime_idle(_pose(source), _target(source), spare=spare) is worker
    mode = "webp_only" if case == "policy" else "auto"
    assert live.switch(transition, 0, mode, object() if case == "session" else session)
    if case in {"session", "policy", "visible"}:
        worker.cancel.assert_called_once_with()
    else:
        worker.cancel.assert_not_called()
        if case == "new_priority":
            demanded = _target(transition)
            assert live.prime_idle(_pose(transition), demanded) is None
            assert demanded.prime_pending
            worker.cancel.assert_called_once_with()
        elif case == "takeoff":
            assert live.switch(moving, 5, mode, session)
            worker.cancel.assert_not_called()
    live.close()
    assert worker.cancel.called
