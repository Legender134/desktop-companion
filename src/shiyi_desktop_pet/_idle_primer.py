"""Prepare a complete idle loop independently of the live playback rate.

Video uses a second MF session and the normal shader on one reusable target.
Image strips come from the existing immutable cache. Workers write only to
offscreen cells. Publication and all composition commits stay on the Qt thread.
"""

from __future__ import annotations

from contextlib import ExitStack
import ctypes as C
import logging
from threading import Event, Thread
from time import monotonic
from typing import TYPE_CHECKING

from ._mf_video_decoder import _ID3D10_MULTITHREAD, CompactHitmask, MFVideoAtlasReader
from ._pet_pack_files import _stat_regular_atlas_file
from ._video_native import HRESULT, PTR, check_hr, com_call, query_interface, release
from .async_preloader import PreloadCancelled

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtGui import QImage

    from ._dcomp_idle import IdleAtlas, IdlePose
    from ._video_shader import _VideoShader
    from .async_preloader import SurfaceCache
    from .render_resources import DecodeSession, ScopedSurfaceCache


_LOG = logging.getLogger(__name__)


class IdlePrimer(Thread):
    """Read one contiguous range. Never seek the live decoder or publish a gap."""

    def __init__(self, device: PTR, session: DecodeSession | None, pose: IdlePose, atlas: IdleAtlas) -> None:
        super().__init__(name="VideoIdle", daemon=True)
        self._device = device  # The parent reader joins us before releasing its reference.
        self._session = session
        self._atlas = atlas
        self._mirror = pose.frame.canonical_x_flipped
        self._opacity = pose.opacity
        self._cancelled = Event()
        self.written = 0
        self._movement_mask = None
        self._preview = getattr(atlas, "preview", None)

    _CLICK_PREFIX = 96

    @property
    def preview_ready(self) -> bool:
        return self._preview is not None and self.written >= self._CLICK_PREFIX

    def cancel(self) -> None:
        self._cancelled.set()
        if self._preview is not None:
            self._preview.set()

    def publish(self, atlas: IdleAtlas) -> None:
        atlas.captured.update(range(self.written))
        atlas.pending += self.written
        # A later foreground seek cancels its former reader, even if this
        # independent strip had already finished. Publish only the complete
        # range and its own hit map, never a partial or retired surface.
        if self._movement_mask is not None and atlas.complete and not atlas.retired:
            atlas.mask, self._movement_mask = self._movement_mask, None
        if self._cancelled.is_set() and not atlas.complete:
            atlas.prime_pending = True

    def run(self) -> None:
        try:
            with ExitStack() as resources:
                if self._session is not None:
                    resources.enter_context(self._session.processing())
                if self._cancelled.is_set():
                    return
                video = self._atlas.video
                _stat_regular_atlas_file(video.path, "Missing atlas video", "Linked atlas video")
                reader = resources.enter_context(MFVideoAtlasReader(
                    video.path, self._device, bit_depth=video.bit_depth, codec=video.codec,
                ))
                if not self._cancelled.is_set():
                    self._prepare(resources, reader)
                if (not self._cancelled.is_set() and getattr(self._atlas, "motion", None)
                        and self.written == self._atlas.spec.frame_count and video.hitmask_path is not None):
                    _stat_regular_atlas_file(video.hitmask_path, "Missing hitmask", "Linked hitmask")
                    mask = CompactHitmask.load(video.hitmask_path)
                    if mask.frame_count == video.frame_count:
                        self._movement_mask = mask
        except PreloadCancelled:
            pass
        except Exception as exc:
            # A second decoder is optional. The foreground still has its own
            # samples and can supply remaining cells by playing normally.
            _LOG.debug("Continuing without idle read-ahead: %s", exc)
        finally:
            # The playback worker can outlive this loop and the associated pack.
            self._atlas = self._session = None

    def _prepare(self, resources: ExitStack, reader: MFVideoAtlasReader) -> None:
        from ._video_shader import _TextureDesc, _VideoShader

        context = PTR()
        com_call(self._device, 40, None, (PTR,), C.byref(context))  # GetImmediateContext
        if not context:
            return
        resources.callback(release, context)
        guard = query_interface(self._device, _ID3D10_MULTITHREAD, "QueryInterface(ID3D10Multithread)")
        resources.callback(release, guard)
        w, h = self._atlas.size
        desc = _TextureDesc(width=w, height=h, mip_levels=1, array_size=1, format=87, bind_flags=0x20)
        desc.sample.Count = 1
        target = PTR()
        check_hr(com_call(self._device, 5, HRESULT, (PTR, PTR, PTR), C.byref(desc), None,
                          C.byref(target)), "CreateTexture2D(idle)")
        if not target:
            return
        resources.callback(release, target)
        shader = _VideoShader(self._device, context)
        resources.callback(shader.close)
        self._fill(reader, shader, guard, context, target)

    def _fill(self, reader: MFVideoAtlasReader, shader: _VideoShader, guard: PTR, context: PTR, target: PTR) -> None:
        atlas = self._atlas
        first, video = atlas.first, atlas.video
        if first:
            reader.seek_position(int(first * 10_000_000 / video.fps))
        skipped = 0
        # Render both directions from the same texture. Reflecting the final
        # BGRA pixels changes the shader's fractional sampling near edges.
        views = ((self._mirror, 0),)
        if offset := getattr(atlas, "reverse_start", 0):
            views += ((not self._mirror, offset),)
        while self.written < atlas.spec.frame_count and not self._cancelled.is_set():
            if self.written == self._CLICK_PREFIX and self._preview is not None:
                # Stop submitting GPU work while the double-click timer runs.
                # Promotion or cancellation signals this outside the draw lock.
                self._preview.wait(1.0)
                if self._cancelled.is_set():
                    return
            if atlas.spec.loops is not None and self.written and self.written % 6 == 0 and self._cancelled.wait(.001):
                return
            frame = reader.read_next_frame()
            if frame is None:
                return
            with frame:
                if self._cancelled.is_set():
                    return
                cell = round(frame.timestamp_100ns * video.fps / 10_000_000)
                if not self.written and 0 <= cell < first and skipped < first:
                    skipped += 1
                    continue
                if cell != first + self.written or frame.height % 2:
                    return
                for mirror, page in views:
                    # Keep worker use of the immediate context out of DXGI calls.
                    # The device guard also protects the two shaders' shared state.
                    with atlas._draw_lock:
                        if self._cancelled.is_set():
                            return
                        shader.render(
                            frame.texture, frame.subresource_index, target,
                            (frame.width, frame.height // 2), atlas.size, is_p010=frame.is_p010,
                            full_range=video.color_range == "full", mirror=mirror,
                            alpha_floor=1.5 / 255, opacity=self._opacity, guard=guard,
                        )
                    if self._cancelled.is_set() or not atlas.write_cell(context, target, page + self.written):
                        return
            self.written += 1


class StripPrimer(Thread):
    """Copy ready WebP cells independently of the frames the GUI happened to show."""

    def __init__(
        self, atlas: IdleAtlas, cache: SurfaceCache | ScopedSurfaceCache, keys: tuple, upload: Callable,
        *, max_wait: float | None = None,
    ) -> None:
        super().__init__(name="IdleStrips", daemon=True)
        self._atlas = atlas
        self._cache = cache
        self._keys = keys
        self._upload = upload
        self._max_wait = max_wait
        self._cancelled = Event()
        self._masks: dict[int, QImage] = {}

    def cancel(self) -> None:
        self._cancelled.set()
        # The window retains the last thread for shutdown. It may already
        # have finished without the presenter getting a chance to publish.
        self._masks.clear()

    def publish(self, atlas: IdleAtlas) -> None:
        atlas.captured.update(self._masks)
        atlas.pending += len(self._masks)
        atlas._alpha.update(self._masks)
        self._masks.clear()

    def run(self) -> None:
        try:
            self._fill()
        except Exception as exc:
            _LOG.debug("Continuing with live strip uploads: %s", exc)
        finally:
            if self._cancelled.is_set():
                # A copy that was in flight at cancellation can finish later.
                self._masks.clear()
            self._atlas = self._cache = self._upload = None
            self._keys = ()

    def _fill(self) -> None:
        atlas = self._atlas
        remaining = dict(enumerate(self._keys))
        misses = 0
        deadline = monotonic() + (self._max_wait or max(6, 2 * atlas.spec.cycle_ms / 1000))
        while remaining and monotonic() < deadline:
            for index, key in tuple(remaining.items()):
                if self._cancelled.is_set():
                    return
                ready = self._cache.cached_frame(key)
                if ready is None:
                    # Leave loading, cache admission and eviction to the normal
                    # strip preloader. Bound the cost of waiting for later rows.
                    misses += 1
                    if misses >= min(24, len(remaining)):
                        misses = 0
                        if self._cancelled.wait(0.025):
                            return
                    continue
                frame, image, mask = ready
                del remaining[index]
                if (mask is not None or frame.mirrored or frame.canonical_x_flipped
                        or frame.image is not image or frame.body_image is not image):
                    continue
                alpha = atlas.alpha_mask(image)
                if self._cancelled.is_set() or not atlas.write_strip(self._upload, image, index):
                    return
                self._masks[index] = alpha
