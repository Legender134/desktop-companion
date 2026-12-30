"""Bounded per-window Media Foundation playback, driven by the existing action clock."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
import logging
from threading import Condition, Thread
from time import monotonic
from typing import TYPE_CHECKING

from ._mf_video_decoder import (
    CompactHitmask,
    DecodedGpuFrame,
    HardwareVideoFallbackError,
    MFSharedDeviceManager,
    MFVideoAtlasReader,
    VideoAssetError,
)
from ._pet_pack_files import _stat_regular_atlas_file
from ._video_native import device_lost, release, retain_device
from .async_preloader import PreloadCancelled
from .hardware_capabilities import DEFAULT_VIDEO_BREAKER, cached_hardware_capabilities, can_use_hardware_video

if TYPE_CHECKING:
    from collections.abc import Callable

    from ._dcomp_idle import IdleAtlas, IdlePose
    from ._idle_primer import IdlePrimer
    from .models import ActionKey, VideoAtlasDefinition
    from .render_resources import DecodeSession


_LOG = logging.getLogger(__name__)
_REAL_MF_READER = MFVideoAtlasReader
_LOOKAHEAD_WINDOW = 5  # Current target + up to 4 future frames.
_MAX_VIDEO_WINDOW = 11  # At 80 poses/s, keep at most 125 ms ahead of the current pose.
_SEEK_THRESHOLD_FRAMES = 24
# A previously confirmed keyframe can still help after the backlog has
# fallen below the normal seek threshold. Avoid short, costly flushes.
_MIN_SYNC_ADVANCE = _SEEK_THRESHOLD_FRAMES // 2
_PENDING_GRACE_SECONDS = 0.16
_PENDING_MISSES = 3
_IDLE_READ_WARNING_SECONDS = 0.030  # About two missed refills at 60 fps.
# Keep small masks inline. Large effect masks can spend a frame inflating.
_MASK_OVERLAP_BYTES = 128 * 1024


def _video_window_limit(frame: DecodedGpuFrame) -> int:
    """Limit extra live YUV samples to 1/64 of dedicated memory per playing clip."""
    # The decoded height already includes the stacked alpha plane.
    pixels = frame.width * frame.height
    size = pixels * 3 if frame.is_p010 else (pixels * 3 + 1) // 2
    budget = cached_hardware_capabilities().dedicated_vram_bytes // 64
    extra = budget // size if size > 0 else 0
    return min(_MAX_VIDEO_WINDOW, _LOOKAHEAD_WINDOW + extra)


@dataclass(slots=True)
class BufferedPoses:
    """Already decoded outgoing samples owned exclusively by the GUI thread."""

    action: ActionKey
    video: VideoAtlasDefinition
    mask: CompactHitmask
    frames: dict[int, DecodedGpuFrame]

    def release(self) -> None:
        for frame in self.frames.values():
            frame.release()
        self.frames.clear()


class VideoPlayback:
    """Open, read, seek and switch atlases on one persistent COM/MF thread.

    Keeping one ``MFSharedDeviceManager`` alive across action switches avoids
    re-initializing Media Foundation and NVDEC (which otherwise incurs a 100-360 ms
    cold-load penalty) and eliminates handoff races between retiring and new decoders.
    """

    def __init__(
        self, video: VideoAtlasDefinition, device: int, index: int, mode: str,
        session: DecodeSession | None, notify: Callable[[VideoPlayback], None],
        *, speculative: bool = False,
    ):
        self._speculative = speculative
        self.video = video
        self.device = device
        self.mask: CompactHitmask | None = None
        self.mask_failed = False
        self.frame: DecodedGpuFrame | None = None
        self.buffered: BufferedPoses | None = None
        self.index = -1
        self._condition = Condition()
        self._target = index
        self._loop: tuple[int, int] | None = None
        self._wide_end: int | None = None
        self._idle_read: tuple[int, tuple[int, int], int, float] | None = None
        self._mode = mode
        self._session = session
        self._generation = 0
        self._ready_generation = 0
        self._ready: dict[int, DecodedGpuFrame] = {}
        self._missing_since: float | None = None
        self._last_miss: int | None = None
        self._misses = 0
        self.failed_video: VideoAtlasDefinition | None = None
        self.lost_device = False
        self._closed = False
        self._primer: IdlePrimer | None = None
        self._priming_movement = False
        self.finished = False
        self._notify = notify
        self._device_ref = retain_device(device)
        try:
            self._worker = Thread(
                target=self._run, daemon=True, name="VideoAtlas",
            )
            self._worker.start()
        except BaseException:
            release(self._device_ref)
            raise

    @property
    def failed_asset(self) -> bool:
        return self.failed_video is not None

    @property
    def target(self) -> int:
        return self._target

    @property
    def overdue(self) -> bool:
        """Only exact claims reset grace. Late completions cannot starve WebP."""
        return self._misses >= _PENDING_MISSES or (
            self._missing_since is not None and monotonic() - self._missing_since >= _PENDING_GRACE_SECONDS
        )

    def _reset_progress(self) -> None:
        self._missing_since = self._last_miss = None
        self._misses = 0

    def has_ready(self, index: int) -> bool:
        with self._condition:
            return (
                not self._closed
                and self._ready_generation == self._generation
                and (index == self.index or index in self._ready)
            )

    def take_idle_fallback(self, index: int) -> int | None:
        """Claim a late idle read once while buffered poses are still playing."""
        with self._condition:
            if self._idle_read is None or self._closed:
                return None
            generation, loop, cell, deadline = self._idle_read
            if (generation != self._generation or loop != self._loop or self.index != self._target
                    or self.index != loop[0] + index or cell == self.index or cell in self._ready
                    or monotonic() < deadline):
                return None
            self._idle_read = None
            return cell - loop[0]

    def join(self, timeout: float | None = None) -> bool:
        if self._worker.is_alive():
            self._worker.join(timeout=timeout)
        return not self._worker.is_alive()

    def prime_idle(self, pose: IdlePose, atlas: IdleAtlas, *, spare: bool = False) -> IdlePrimer | None:
        """Share the live device's lifetime without seeking the foreground reader."""
        from ._idle_primer import IdlePrimer

        with self._condition:
            if self._closed or self._mode != "auto" or (not spare and self.video is not pose.video):
                return None
            if self._primer is not None and self._primer.is_alive():
                if not spare and self._priming_movement:
                    self._primer.cancel()
                atlas.prime_pending = True
                return None
            primer = IdlePrimer(self._device_ref, self._session, pose, atlas)
            try:
                primer.start()
            except (OSError, RuntimeError):
                return None
            self._primer = primer
            self._priming_movement = spare
            return primer

    def switch(
        self, video: VideoAtlasDefinition, index: int, mode: str, session: DecodeSession | None,
        *, outgoing: ActionKey | None = None, required: tuple[int, ...] = (),
    ) -> bool:
        """Retarget one worker. A preemptive switch must cover every remaining pose."""
        with self._condition:
            if self._closed or self.finished:
                return False
            if self.video == video and self._mode == mode and self._session is session:
                if required:
                    return False
                if index != self._target or self._loop is not None or self._wide_end is not None:
                    self._target = index
                    self._loop = None
                    self._wide_end = None
                    self._condition.notify()
                return True
            # Move, never copy or re-decode, at most the normal lookahead.
            # The new reader can open while these exact samples are displayed.
            save = (outgoing is not None and self.mask is not None and self._session is session
                    and self._mode == mode and self._ready_generation == self._generation)
            if required and (not save or len(required) >= _LOOKAHEAD_WINDOW
                             or any(i not in self._ready for i in required)):
                return False
            retired, self.buffered = self.buffered, None
            if save and self._ready:
                keys = required or tuple(self._ready)[:_LOOKAHEAD_WINDOW - 1]
                self.buffered = BufferedPoses(
                    outgoing, self.video, self.mask, {i: self._ready.pop(i) for i in dict.fromkeys(keys)},
                )
            previous, self.frame = self.frame, None
            stale_ready, self._ready = self._ready, {}
            self.index = -1
            self.mask = None
            self.mask_failed = False
            self.video = video
            self._target = index
            self._loop = None
            self._wide_end = None
            # The independent movement reader can finish during takeoff or
            # landing on the same device. A demanded clip still has priority.
            if self._primer is not None and (
                not self._priming_movement or self._mode != mode or self._session is not session
            ):
                self._primer.cancel()
            self._mode = mode
            self._session = session
            self._generation += 1
            self._reset_progress()
            self._ready_generation = self._generation
            self._condition.notify()
        if retired is not None:
            retired.release()
        if previous is not None:
            previous.release()
        for stale in stale_ready.values():
            stale.release()
        return True

    def request(
        self, index: int, *, loop: tuple[int, int] | None = None, wide_end: int | None = None,
    ) -> bool:
        """Claim only the exact cell. A miss leaves the WebP scheduler in charge."""
        with self._condition:
            if self._closed or self.finished:
                return False
            if loop is not None and not 0 <= loop[0] <= index < loop[1] <= self.video.frame_count:
                loop = None
            if wide_end is not None and (loop is not None or not index < wide_end <= self.video.frame_count):
                wide_end = None
            if index != self._target or loop != self._loop or wide_end != self._wide_end:
                self._target = index
                self._loop = loop
                self._wide_end = wide_end
                self._condition.notify()
            if self._ready_generation != self._generation:
                return False
            if index == self.index:
                self._reset_progress()
                return True
            decoded = self._ready.pop(index, None)
            if decoded is None:
                if self._missing_since is None:
                    self._missing_since = monotonic()
                if self._last_miss != index:
                    self._misses += 1
                    self._last_miss = index
                return False
            self._reset_progress()
            self._speculative = False
            previous, self.frame = self.frame, decoded
            retired, self.buffered = self.buffered, None
            self.index = index
            self._condition.notify()
        if retired is not None:
            retired.release()
        if previous is not None:
            previous.release()
        return True

    def close(self) -> None:
        with self._condition:
            self._closed = True
            if self._primer is not None:
                self._primer.cancel()
            self._condition.notify()
            frame, self.frame = self.frame, None
            retired, self.buffered = self.buffered, None
            self.index = -1
            self.mask = None
        if retired is not None:
            retired.release()
        if frame is not None:
            frame.release()

    def _prepare_mask(self, video: VideoAtlasDefinition, generation: int) -> Thread | None:
        """Overlap inflation of large click maps with opening and reading the first video sample."""
        path = video.hitmask_path
        if path is None:
            return None

        def publish(mask: CompactHitmask | None) -> None:
            with self._condition:
                if self._closed or self._generation != generation:
                    return
                self.mask = mask if mask is not None and mask.frame_count == video.frame_count else None
                failed = self.mask is None
                self.mask_failed = failed
            if failed:
                self._wake_window()

        def inflate(data: bytes) -> None:
            try:
                result = CompactHitmask.from_bytes(data)
            except Exception as exc:
                # A failed helper must still resolve the opening reservation.
                _LOG.warning("Using WebP for hit testing: %s", exc)
                result = None
            publish(result)

        try:
            size = _stat_regular_atlas_file(path, "Missing hitmask", "Linked hitmask")
            if size < _MASK_OVERLAP_BYTES:
                publish(CompactHitmask.load(path))
            else:
                # Keep all file access on the reader, under its pack lease.
                # This helper only sees immutable bytes, never a COM interface.
                with path.open("rb") as source:
                    data = source.read(size + 1)
                if len(data) != size:
                    raise ValueError("Hitmask changed during loading")
                try:
                    worker = Thread(target=inflate, args=(data,), name="VideoHitmask", daemon=True)
                    worker.start()
                except (OSError, RuntimeError):
                    inflate(data)
                else:
                    return worker
        except (OSError, ValueError, MemoryError) as exc:
            _LOG.warning("Using WebP for hit testing: %s", exc)
            publish(None)
        return None

    def _run(self) -> None:
        manager: MFSharedDeviceManager | None = None
        try:
            if MFVideoAtlasReader is _REAL_MF_READER:
                manager = MFSharedDeviceManager(self._device_ref)
            while True:
                with self._condition:
                    if self._closed:
                        return
                    generation = self._generation
                    video = self.video
                    mode = self._mode
                    session = self._session
                if not can_use_hardware_video(
                    video.codec, video.bit_depth, decode_mode=mode, d3d_device=self._device_ref,
                ):
                    return
                with session.processing() if session is not None else nullcontext():
                    if self._closed:
                        return
                    if self._generation != generation:
                        continue
                    mask_worker = self._prepare_mask(video, generation)
                    try:
                        with self._condition:
                            if self._closed:
                                return
                            if self._generation != generation:
                                continue
                        _stat_regular_atlas_file(video.path, "Missing atlas video", "Linked atlas video")
                        reader_kwargs = {"bit_depth": video.bit_depth, "codec": video.codec}
                        if manager is not None:
                            reader_kwargs["manager"] = manager
                        with MFVideoAtlasReader(video.path, self._device_ref, **reader_kwargs) as reader:
                            try:
                                self._decode(reader, video, generation, mask_worker)
                            finally:
                                with self._condition:
                                    remaining, self._ready = self._ready, {}
                                for frame in remaining.values():
                                    frame.release()
                    finally:
                        if mask_worker is not None:
                            # Also cover early close, retargeting and reader failures.
                            mask_worker.join()
                with self._condition:
                    if self._closed:
                        return
                    if self._generation == generation:
                        return
        except PreloadCancelled:
            pass  # The pack was retired before the worker could take its read lease.
        except Exception as exc:
            with self._condition:
                closed = self._closed
                self._closed = True
                current_gen = self._generation
                active_video = self.video
            failed_gen = locals().get("generation", current_gen)
            failed_video = locals().get("video", active_video)
            if not closed and not self._speculative and current_gen == failed_gen:
                if device_lost(exc):
                    self.lost_device = True
                    DEFAULT_VIDEO_BREAKER.record_device_failure(failed_video.codec, self.device, str(exc))
                elif isinstance(exc, HardwareVideoFallbackError) and not isinstance(exc, VideoAssetError):
                    DEFAULT_VIDEO_BREAKER.record_failure(failed_video.codec, str(exc))
                else:
                    # Missing/invalid paths, containers, EOF and sample I/O only
                    # disable the affected source for this pack revision.
                    self.failed_video = failed_video
                _LOG.warning("Video decoder failed for %s, using WebP: %s", failed_video.codec, exc)
        finally:
            with self._condition:
                self._closed = True
                primer = self._primer
            if primer is not None:
                primer.cancel()
                primer.join()
            if manager is not None:
                try:
                    manager.close()
                except Exception:
                    pass
            release(self._device_ref)
            with self._condition:
                self.finished = True
                if self._closed:
                    self.mask = None
            self._wake_window()

    def _wake_window(self) -> None:
        try:
            self._notify(self)
        except RuntimeError:
            self._closed = True  # QWidget was destroyed before the notification.

    def _decode(
        self, reader: MFVideoAtlasReader, video: VideoAtlasDefinition, generation: int,
        mask_worker: Thread | None = None,
    ) -> None:
        position = 0
        no_seek_until = -1
        next_sync = -1
        count = video.frame_count
        fps = video.fps if video.fps > 0 else 60.0
        can_seek_position = callable(getattr(reader, "seek_position", None))
        window_size = min(count, _LOOKAHEAD_WINDOW)
        capacity = None
        idle_warning = _IDLE_READ_WARNING_SECONDS
        watched: int | None = None
        while True:
            with self._condition:
                if self._closed or self._generation != generation:
                    return
                # A shared MP4 can contain the idle loop followed by unrelated actions.
                # Seek back while the final poses are buffered, before frame zero is due.
                first, stop = self._loop or (0, count)
                length = stop - first
                target = self._target
                offset = target - first
                ahead = window_size
                remaining = stop - self._target
                # Leave short clips and opening handoffs at the normal depth.
                # The loop hint is only supplied for contiguous idle samples.
                steady = self.index == target and self.frame is not None
                idle = (steady and self._loop is not None and self._mode == "auto"
                        and fps >= 48 and length >= 2 * _MAX_VIDEO_WINDOW)
                if steady and (idle or self._wide_end is not None):
                    if capacity is None:
                        capacity = _video_window_limit(self.frame)
                        # A short queue can spare only one late refill before
                        # the worker needs time to prepare the fallback rows.
                        if capacity <= 7:
                            idle_warning = 0.018
                    ahead = capacity if idle else max(ahead, min(capacity, self._wide_end - target))
                if first and self.index == self._target and window_size <= remaining <= window_size + 1:
                    # A nonzero clip start can be dozens of samples past
                    # a keyframe. Give the seek two extra ticks even if the
                    # ordinary memory budget only allows a short queue.
                    ahead = max(ahead, remaining + 1)
                wanted = tuple(first + (offset + i) % length for i in range(min(length, ahead)))
                stale = [self._ready.pop(i) for i in tuple(self._ready) if i not in wanted]
                needed = next((i for i in wanted if i != self.index and i not in self._ready), None)
                delayed = self._loop is None and self._misses >= _PENDING_MISSES
                if not delayed:
                    next_sync = -1
                # Keep the deadline across intervening keyframe reads and
                # don't re-arm a consumed hint until the desired cell changes.
                waiting = needed if idle else None
                if waiting != watched:
                    watched = waiting
                    self._idle_read = None if waiting is None else (
                        generation, self._loop, waiting, monotonic() + idle_warning,
                    )
                if needed is None and not stale:
                    self._condition.wait()
                    continue
            for frame in stale:
                frame.release()
            if needed is None:
                continue
            jumped = False
            if needed < position:
                no_seek_until = next_sync = -1
                if can_seek_position and needed >= _SEEK_THRESHOLD_FRAMES:
                    reader.seek_position(int(needed * 10_000_000 / fps))
                    jumped = True
                else:
                    reader.seek_start()
                    position = 0
            elif (can_seek_position and needed > no_seek_until and needed >= next_sync
                  and (needed - position >= _SEEK_THRESHOLD_FRAMES
                       or next_sync >= position + _MIN_SYNC_ADVANCE)):
                timestamp = int(needed * 10_000_000 / fps)
                sync = None
                if position and delayed and callable(query := getattr(reader, "keyframe_times", None)):
                    # Query the media source outside the lock. A transition can
                    # retarget the worker or release its last visible sample.
                    sync = query(timestamp)
                    with self._condition:
                        if self._closed or self._generation != generation:
                            return
                        # Replays within the same file keep the generation.
                        # Keep advancing if the UI simply requested a later pose.
                        if self._loop is not None or self._target < target:
                            next_sync = -1
                            continue
                # Seeking to a non-keyframe can rewind an already late decoder.
                # Decode sequentially until a later sync point can advance it.
                if sync is not None and round(sync[0] * fps / 10_000_000) <= position:
                    # No need to query this same target again at the end
                    # of a file, where a following sync point may be absent.
                    no_seek_until = needed
                    following = round(sync[1] * fps / 10_000_000)
                    next_sync = following if needed < following < count else -1
                elif needed - position >= _SEEK_THRESHOLD_FRAMES or sync is not None:
                    reader.seek_position(timestamp)
                    next_sync = -1
                    jumped = True
            frame = reader.read_next_frame()
            if frame is None:
                if jumped:
                    reader.seek_start()
                    position = 0
                    no_seek_until = needed + _SEEK_THRESHOLD_FRAMES
                    continue
                raise VideoAssetError("Video ended before the declared frameCount")
            if jumped:
                ts = getattr(frame, "timestamp_100ns", None)
                est = round(ts * fps / 10_000_000) if isinstance(ts, int) and ts >= 0 else 0
                if est > needed:
                    frame.release()
                    reader.seek_start()
                    position = 0
                    no_seek_until = needed + _SEEK_THRESHOLD_FRAMES
                    continue
                # A keyframe can be many GOP frames before the target. Decode
                # forward even when that first seek advanced the old position.
                no_seek_until = needed + _SEEK_THRESHOLD_FRAMES
                current, position = est, est + 1
            else:
                current, position = position, position + 1
            if current != needed:
                frame.release()
                continue
            if mask_worker is not None:
                # Never publish a sample without a resolved click target.
                # Cancellation, switches and GUI requests can still take the lock.
                mask_worker.join()
                mask_worker = None
            with self._condition:
                if self._closed or self._generation != generation:
                    frame.release()
                    return
                self._ready_generation = generation
                self._ready[current] = frame
                # The exact cell is published once. Lookahead doesn't change
                # readiness, and request() claims an already-buffered cell inline.
                notify = current == self._target
            if notify:
                self._wake_window()
