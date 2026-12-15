"""Bounded per-window Media Foundation playback, driven by the existing action clock."""

from __future__ import annotations

from contextlib import nullcontext
import logging
from threading import Condition, Thread
from typing import TYPE_CHECKING

from ._mf_video_decoder import (
    CompactHitmask,
    DecodedGpuFrame,
    HardwareVideoFallbackError,
    MFSharedDeviceManager,
    MFVideoAtlasReader,
)
from ._pet_pack_files import _stat_regular_atlas_file
from ._video_native import release, retain_device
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
    def target(self) -> int:
        return self._target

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
            if self._closed:
                return False
            if index != self._target:
                self._target = index
                self._condition.notify()
            if self._ready_generation != self._generation:
                return False
            if index == self.index:
                return True
            decoded = self._ready.pop(index, None)
            if decoded is None:
                return False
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
                current_gen = self._generation
                active_video = self.video
            failed_gen = locals().get("generation", current_gen)
            failed_video = locals().get("video", active_video)
            if not closed and current_gen == failed_gen:
                DEFAULT_VIDEO_BREAKER.record_failure(failed_video.codec, str(exc))
                _LOG.warning("Video decoder failed for %s, using WebP: %s", failed_video.codec, exc)
        finally:
            if manager is not None:
                try:
                    manager.close()
                except Exception:
                    pass
            release(self._device_ref)
            self.finished = True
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
            prev_position = position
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
                raise HardwareVideoFallbackError("Video ended before the declared frameCount")
            if jumped:
                ts = getattr(frame, "timestamp_100ns", None)
                est = round(ts * fps / 10_000_000) if isinstance(ts, int) and ts >= 0 else 0
                if est > needed:
                    frame.release()
                    reader.seek_start()
                    position = 0
                    no_seek_until = needed + _SEEK_THRESHOLD_FRAMES
                    continue
                if est <= prev_position and needed >= prev_position:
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
                notify = (
                    current == self._target
                    or (self.index != self._target and self._target in self._ready)
                )
            if notify:
                self._wake_window()
