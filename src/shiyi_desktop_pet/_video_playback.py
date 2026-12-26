"""Bounded per-window Media Foundation playback, driven by the existing action clock."""

from __future__ import annotations

from contextlib import nullcontext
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
from .hardware_capabilities import DEFAULT_VIDEO_BREAKER, can_use_hardware_video

if TYPE_CHECKING:
    from collections.abc import Callable

    from .models import VideoAtlasDefinition
    from .render_resources import DecodeSession


_LOG = logging.getLogger(__name__)
_REAL_MF_READER = MFVideoAtlasReader
_LOOKAHEAD_WINDOW = 5  # Current target + up to 4 future frames (well within NVDEC DPB).
_SEEK_THRESHOLD_FRAMES = 24
_PENDING_GRACE_SECONDS = 0.16
_PENDING_MISSES = 3


class VideoPlayback:
    """Open, read, seek and switch atlases on one persistent COM/MF thread.

    Keeping one ``MFSharedDeviceManager`` alive across action switches avoids
    re-initializing Media Foundation and NVDEC (which otherwise incurs a 100-360 ms
    cold-load penalty) and eliminates handoff races between retiring and new decoders.
    """

    def __init__(
        self, video: VideoAtlasDefinition, device: int, index: int, mode: str,
        session: DecodeSession | None, notify: Callable[[VideoPlayback], None],
    ):
        self.video = video
        self.device = device
        self.mask: CompactHitmask | None = None
        self.mask_failed = False
        self.frame: DecodedGpuFrame | None = None
        self.index = -1
        self._condition = Condition()
        self._target = index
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

    def join(self, timeout: float | None = None) -> bool:
        if self._worker.is_alive():
            self._worker.join(timeout=timeout)
        return not self._worker.is_alive()

    def switch(
        self, video: VideoAtlasDefinition, index: int, mode: str, session: DecodeSession | None,
    ) -> bool:
        """Retarget this live worker to *video* without tearing down Media Foundation."""
        with self._condition:
            if self._closed or self.finished:
                return False
            if self.video == video and self._mode == mode and self._session is session:
                if index != self._target:
                    self._target = index
                    self._condition.notify()
                return True
            previous, self.frame = self.frame, None
            stale_ready, self._ready = self._ready, {}
            self.index = -1
            self.mask = None
            self.mask_failed = False
            self.video = video
            self._target = index
            self._mode = mode
            self._session = session
            self._generation += 1
            self._reset_progress()
            self._ready_generation = self._generation
            self._condition.notify()
        if previous is not None:
            previous.release()
        for stale in stale_ready.values():
            stale.release()
        return True

    def request(self, index: int) -> bool:
        """Claim only the exact cell. A miss leaves the WebP scheduler in charge."""
        with self._condition:
            if self._closed or self.finished:
                return False
            if index != self._target:
                self._target = index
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
            previous, self.frame = self.frame, decoded
            self.index = index
            self._condition.notify()
        if previous is not None:
            previous.release()
        return True

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify()
            frame, self.frame = self.frame, None
            self.index = -1
            self.mask = None
        if frame is not None:
            frame.release()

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
                    mask: CompactHitmask | None = None
                    mask_failed = False
                    if video.hitmask_path is not None:
                        try:
                            _stat_regular_atlas_file(video.hitmask_path, "Missing hitmask", "Linked hitmask")
                            loaded = CompactHitmask.load(video.hitmask_path)
                            if loaded.frame_count == video.frame_count:
                                mask = loaded
                            else:
                                mask_failed = True
                        except (ValueError, OSError) as exc:
                            # Optional input metadata must not trip a codec for unrelated pets.
                            mask_failed = True
                            _LOG.warning("Using WebP for hit testing: %s", exc)
                    with self._condition:
                        if self._closed:
                            return
                        if self._generation != generation:
                            continue
                        self.mask = mask
                        self.mask_failed = mask_failed
                    if mask_failed:
                        self._wake_window()
                    _stat_regular_atlas_file(video.path, "Missing atlas video", "Linked atlas video")
                    reader_kwargs = {"bit_depth": video.bit_depth, "codec": video.codec}
                    if manager is not None:
                        reader_kwargs["manager"] = manager
                    with MFVideoAtlasReader(video.path, self._device_ref, **reader_kwargs) as reader:
                        try:
                            self._decode(reader, video, generation)
                        finally:
                            with self._condition:
                                remaining, self._ready = self._ready, {}
                            for frame in remaining.values():
                                frame.release()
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
            if not closed and current_gen == failed_gen:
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
    ) -> None:
        position = 0
        no_seek_until = -1
        count = video.frame_count
        fps = video.fps if video.fps > 0 else 60.0
        can_seek_position = callable(getattr(reader, "seek_position", None))
        window_size = min(count, _LOOKAHEAD_WINDOW)
        while True:
            with self._condition:
                if self._closed or self._generation != generation:
                    return
                # Preserve the exact target and up to 4 cells of lookahead, including the loop seam.
                wanted = tuple((self._target + i) % count for i in range(window_size))
                stale = [self._ready.pop(i) for i in tuple(self._ready) if i not in wanted]
                needed = next((i for i in wanted if i != self.index and i not in self._ready), None)
                if needed is None and not stale:
                    self._condition.wait()
                    continue
            for frame in stale:
                frame.release()
            if needed is None:
                continue
            jumped = False
            if needed < position:
                no_seek_until = -1
                if can_seek_position and needed >= _SEEK_THRESHOLD_FRAMES:
                    reader.seek_position(int(needed * 10_000_000 / fps))
                    jumped = True
                else:
                    reader.seek_start()
                    position = 0
            elif (can_seek_position and needed > no_seek_until
                  and needed - position >= _SEEK_THRESHOLD_FRAMES):
                reader.seek_position(int(needed * 10_000_000 / fps))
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
