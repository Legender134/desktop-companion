"""Register animation frames in a common coordinate system."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from math import ceil, cos, floor, isfinite, radians, sin
import os
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps

from .spec import AlignConfig, EndPoseFit, NormalizedRegion, RgbGain

_OPAQUE_ALPHA = 24
_OPAQUE_LUT = [0] * _OPAQUE_ALPHA + [255] * (256 - _OPAQUE_ALPHA)


@dataclass(frozen=True)
class FrameGeometry:
    bbox: tuple[int, int, int, int]
    footline_y: float
    anchor_x: float
    area: int

    @property
    def height(self) -> int:
        return self.bbox[3] - self.bbox[1]


@dataclass(frozen=True)
class StabilizationMetrics:
    max_footline_drift_px: float
    max_anchor_x_drift_px: float
    area_cv: float
    edge_clipped_frames: int


class DiskFrameSequence(Sequence[Image.Image]):
    """Disk-backed RGBA frame sequence with O(1) RAM and zero-copy lazy mirroring."""

    def __init__(self, paths: Sequence[Path], *, mirror: bool = False) -> None:
        self._paths: tuple[Path, ...] = tuple(paths)
        self._mirror = mirror

    def __len__(self) -> int:
        return len(self._paths)

    def _load(self, path: Path) -> Image.Image:
        with Image.open(path) as im:
            rgba = im.convert("RGBA")
        return ImageOps.mirror(rgba) if self._mirror else rgba

    def __getitem__(self, index: int | slice) -> Any:
        if isinstance(index, slice):
            return [self._load(p) for p in self._paths[index]]
        return self._load(self._paths[index])

    def __iter__(self) -> Iterator[Image.Image]:
        for p in self._paths:
            yield self._load(p)

    def mirrored(self) -> DiskFrameSequence:
        return DiskFrameSequence(self._paths, mirror=not self._mirror)


@dataclass(frozen=True)
class AlignedAction:
    frames: Sequence[Image.Image]
    highres_frames: Sequence[Image.Image]
    metrics: StabilizationMetrics
    allow_vertical_motion: bool
    stabilize_body_motion: bool = False

    def mirrored(self) -> AlignedAction:
        frames: Sequence[Image.Image] = (
            self.frames.mirrored()
            if isinstance(self.frames, DiskFrameSequence)
            else tuple(ImageOps.mirror(frame) for frame in self.frames)
        )
        highres: Sequence[Image.Image] = (
            self.highres_frames.mirrored()
            if isinstance(self.highres_frames, DiskFrameSequence)
            else tuple(ImageOps.mirror(frame) for frame in self.highres_frames)
        )
        return replace(self, frames=frames, highres_frames=highres)

    def with_warm_rgb_gain(self, start: RgbGain | None, end: RgbGain | None = None) -> AlignedAction:
        """Grade aligned RGB before packing, preserving source mattes and alpha."""
        if start is None:
            return self
        end = start if end is None else end
        last_index = max(1, len(self.frames) - 1)
        has_highres = len(self.highres_frames) == len(self.frames)
        native: list[Image.Image] = []
        highres: list[Image.Image] = []
        for index, frame in enumerate(self.frames):
            preview = self.highres_frames[index] if has_highres else None
            phase = index / last_index
            gain = tuple(a * (1.0 - phase) + b * phase for a, b in zip(start, end, strict=True))
            if gain == (1.0, 1.0, 1.0):
                native.append(frame)
                if preview is not None:
                    highres.append(preview)
                continue
            # The fourth table keeps every alpha level intact, including soft edges.
            lut = [
                round(min(value * min(factor, 255.0), 255))
                for factor in gain
                for value in range(256)
            ]
            lut.extend(range(256))
            graded = frame.point(lut)
            native.append(graded)
            if preview is not None:
                highres.append(graded if preview is frame else preview.point(lut))
        return replace(self, frames=tuple(native), highres_frames=tuple(highres))


def measure_geometry(frame: Image.Image) -> FrameGeometry:
    y, x = np.nonzero(np.asarray(frame.getchannel("A")) >= _OPAQUE_ALPHA)
    if y.size == 0:
        raise ValueError("frame has no foreground at alpha >= 24")
    x0, x1 = int(x.min()), int(x.max()) + 1
    y0, y1 = int(y.min()), int(y.max()) + 1
    lower_body = y >= y1 - 0.25 * (y1 - y0) - 0.5
    return FrameGeometry(
        (x0, y0, x1, y1),
        float(np.percentile(y, 99)),
        float(np.median(x[lower_body])),
        int(y.size),
    )


@dataclass(frozen=True)
class AxisMotion:
    span_px: float
    max_step_px: float | None
    loop_seam_px: float | None


@dataclass(frozen=True)
class BodyMotion:
    upper_body_method: str
    visible_frames: int
    matched_frames: int
    upper_body_x: AxisMotion | None
    upper_body_y: AxisMotion | None
    lower_body_x: AxisMotion | None
    lower_body_y: AxisMotion | None


@dataclass(frozen=True)
class _SilhouetteLandmarks:
    top: int
    height: int
    upper_x: float
    upper_y: float
    lower_x: float
    lower_y: float


def _silhouette_landmarks(frame: Image.Image) -> _SilhouetteLandmarks | None:
    alpha = np.asarray(frame.getchannel("A"))
    y, x = np.nonzero(alpha >= 128)
    if y.size == 0:
        y, x = np.nonzero(alpha >= _OPAQUE_ALPHA)
    if y.size == 0:
        return None
    top = int(y.min())
    bottom = int(y.max()) + 1
    height = bottom - top
    upper = y < top + max(1, round(0.18 * height))
    lower = y >= bottom - max(1, round(0.20 * height))
    return _SilhouetteLandmarks(
        top, height, float(np.median(x[upper])), float(np.median(y[upper])),
        float(np.median(x[lower])), float(np.percentile(y, 99)),
    )


def _gray_patch(image: Image.Image, box: tuple[int, int, int, int]) -> np.ndarray:
    patch = np.asarray(image.crop(box), dtype=np.float32)
    luminance = cv2.cvtColor(patch[:, :, :3], cv2.COLOR_RGB2GRAY)
    return 128 + (luminance - 128) * (patch[:, :, 3] / 255)


def _upper_body_offsets(
    frames: Sequence[Image.Image],
    landmark: _SilhouetteLandmarks | None,
    reference_index: int = 0,
) -> list[tuple[int, int] | None]:
    """Locate a fixed upper-body template within a bounded search in each cell."""
    if landmark is None or landmark.height < 5:
        return [None] * len(frames)
    width, height = frames[0].size
    center_x = round(landmark.upper_x)
    half_width = max(3, round(0.25 * landmark.height))
    left = max(0, center_x - half_width)
    right = min(width, center_x + half_width + 1)
    top = max(0, landmark.top - 2)
    bottom = min(height, landmark.top + max(5, round(0.45 * landmark.height)))
    template = _gray_patch(frames[reference_index], (left, top, right, bottom))
    if min(template.shape) < 5 or template.std() < 4:
        return [None] * len(frames)

    margin = max(8, min(width, height) // 14)
    search = (
        max(0, left - margin), max(0, top - margin),
        min(width, right + margin), min(height, bottom + margin),
    )
    origin_x, origin_y = left - search[0], top - search[1]
    ds = max(1, min(width, height) // 320)
    if ds > 1:
        tpl_h, tpl_w = template.shape
        ds_tw = max(5, tpl_w // ds)
        ds_th = max(5, tpl_h // ds)
        ds_tpl = cv2.resize(template, (ds_tw, ds_th), interpolation=cv2.INTER_AREA)
        scale_x = ds_tw / tpl_w
        scale_y = ds_th / tpl_h
        ds_sw = max(ds_tw + 4, round((search[2] - search[0]) * scale_x))
        ds_sh = max(ds_th + 4, round((search[3] - search[1]) * scale_y))
        ds_margin = max(4, round(margin * min(scale_x, scale_y)))
        ds_ox = round(origin_x * scale_x)
        ds_oy = round(origin_y * scale_y)

    def _match_one(frame: Image.Image) -> tuple[int, int] | None:
        patch = _gray_patch(frame, search)
        if ds == 1:
            scores = cv2.matchTemplate(patch, template, cv2.TM_CCOEFF_NORMED)
            _, confidence, _, (x, y) = cv2.minMaxLoc(scores)
            dx, dy = x - origin_x, y - origin_y
            if not isfinite(confidence) or confidence < 0.75 or max(abs(dx), abs(dy)) >= margin:
                return None
            # The neighborhood of one peak may have several near-identical scores.
            # Only a distinct peak outside that neighborhood makes the match ambiguous.
            scores[max(0, y - 2):y + 3, max(0, x - 2):x + 3] = -1
            return (dx, dy) if confidence - float(scores.max()) >= 0.025 else None

        ds_patch = cv2.resize(patch, (ds_sw, ds_sh), interpolation=cv2.INTER_AREA)
        scores = cv2.matchTemplate(ds_patch, ds_tpl, cv2.TM_CCOEFF_NORMED)
        _, confidence, _, (cx, cy) = cv2.minMaxLoc(scores)
        cdx, cdy = cx - ds_ox, cy - ds_oy
        if not isfinite(confidence) or confidence < 0.75 or max(abs(cdx), abs(cdy)) >= ds_margin:
            return None
        # Apply the same ~2 logical-px peak suppression neighborhood as 1x cells.
        scores[max(0, cy - 2):cy + 3, max(0, cx - 2):cx + 3] = -1
        if confidence - float(scores.max()) < 0.025:
            return None
        # Refine to exact native-cell pixels within a local +/- (ds + 2) window.
        est_x = round(cx / scale_x)
        est_y = round(cy / scale_y)
        pad = ds + 2
        rx0 = max(0, est_x - pad)
        ry0 = max(0, est_y - pad)
        rx1 = min(patch.shape[1], est_x + template.shape[1] + pad)
        ry1 = min(patch.shape[0], est_y + template.shape[0] + pad)
        sub_scores = cv2.matchTemplate(patch[ry0:ry1, rx0:rx1], template, cv2.TM_CCOEFF_NORMED)
        _, fine_conf, _, (fx, fy) = cv2.minMaxLoc(sub_scores)
        dx, dy = (rx0 + fx) - origin_x, (ry0 + fy) - origin_y
        if not isfinite(fine_conf) or fine_conf < 0.75 or max(abs(dx), abs(dy)) >= margin:
            return None
        return (dx, dy)

    if ds > 1 and len(frames) >= 16:
        workers = min(8, max(1, os.cpu_count() or 1))
        batch_limit = workers * 2
        positions: list[tuple[int, int] | None] = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = []
            for idx in range(len(frames)):
                pending.append(pool.submit(lambda i=idx: _match_one(frames[i])))
                if len(pending) >= batch_limit:
                    positions.append(pending.pop(0).result())
            for fut in pending:
                positions.append(fut.result())
        return positions
    return [_match_one(frame) for frame in frames]


def _axis_motion(positions: Iterable[float | None], *, loop: bool) -> AxisMotion | None:
    positions = tuple(positions)
    known = [value for value in positions if value is not None]
    if not known:
        return None
    steps = [abs(a - b) for a, b in zip(positions, positions[1:]) if a is not None and b is not None]
    first, last = positions[0], positions[-1]
    return AxisMotion(
        max(known) - min(known),
        max(steps, default=0.0 if len(positions) == 1 else None),
        abs(last - first) if loop and first is not None and last is not None else None,
    )


def measure_body_motion(
    frames: Sequence[Image.Image], *, loop: bool, effect_only: frozenset[int] = frozenset(),
) -> BodyMotion:
    """Measure native-cell motion from visible upper and lower foreground."""
    if isinstance(frames, DiskFrameSequence) and len(frames) >= 16:
        workers = min(8, max(1, os.cpu_count() or 1))
        batch_limit = workers * 2
        landmarks: list[_SilhouetteLandmarks | None] = []

        def _lm_one(index: int) -> _SilhouetteLandmarks | None:
            if index in effect_only:
                return None
            return _silhouette_landmarks(frames[index])

        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = []
            for index in range(len(frames)):
                pending.append(pool.submit(_lm_one, index))
                if len(pending) >= batch_limit:
                    landmarks.append(pending.pop(0).result())
            for fut in pending:
                landmarks.append(fut.result())
    else:
        landmarks = [
            None if index in effect_only else _silhouette_landmarks(frame)
            for index, frame in enumerate(frames)
        ]
    reference = next((index for index, point in enumerate(landmarks) if point is not None), None)
    offsets = [None] * len(frames)
    if reference is not None:
        track = _upper_body_offsets(frames, landmarks[reference], reference)
        offsets = [offset if point is not None else None for offset, point in zip(track, landmarks, strict=True)]
    matched = sum(offset is not None for offset in offsets)
    visible = sum(landmark is not None for landmark in landmarks)
    if matched and matched == len(frames) - len(effect_only):
        method = "upper_body_template"
        upper_x = [offset[0] if offset is not None else None for offset in offsets]
        upper_y = [offset[1] if offset is not None else None for offset in offsets]
    else:
        method = "opaque_silhouette" if visible else "unavailable"
        upper_x = [landmark.upper_x if landmark else None for landmark in landmarks]
        upper_y = [landmark.upper_y if landmark else None for landmark in landmarks]
    lower_x = [landmark.lower_x if landmark else None for landmark in landmarks]
    lower_y = [landmark.lower_y if landmark else None for landmark in landmarks]
    return BodyMotion(
        method, visible, matched, _axis_motion(upper_x, loop=loop), _axis_motion(upper_y, loop=loop),
        _axis_motion(lower_x, loop=loop), _axis_motion(lower_y, loop=loop),
    )


def _translation_limits(
    frame: Image.Image,
) -> tuple[tuple[int, int], tuple[int, int]]:
    bounds = frame.getchannel("A").getbbox()
    if bounds is None:
        return (0, 0), (0, 0)
    left, top, right, bottom = bounds
    # Preserve even the faintest alpha and reserve a clear edge where one exists.
    return (
        (min(0, 1 - left), max(0, frame.width - 1 - right)),
        (min(0, 1 - top), max(0, frame.height - 1 - bottom)),
    )


def _translate(frame: Image.Image, shift: tuple[int, int]) -> Image.Image:
    if shift == (0, 0):
        return frame
    output = Image.new("RGBA", frame.size)
    output.paste(frame, shift)
    return output


def _stabilize_body_motion(rendered: list[Image.Image], previews: list[Image.Image]) -> None:
    offsets = _upper_body_offsets(rendered, _silhouette_landmarks(rendered[0]))
    if offsets[0] != (0, 0):
        return
    preview_scale = min(previews[0].width / rendered[0].width, previews[0].height / rendered[0].height)
    for index, offset in enumerate(offsets):
        if offset is None or offset == (0, 0):
            continue
        frame, preview = rendered[index], previews[index]
        native_limits = _translation_limits(frame)
        preview_limits = _translation_limits(preview)
        shifts = []
        for delta, (native_lo, native_hi), (preview_lo, preview_hi) in zip(
            offset, native_limits, preview_limits, strict=True,
        ):
            low = max(native_lo, ceil(preview_lo / preview_scale))
            high = min(native_hi, floor(preview_hi / preview_scale))
            shifts.append(min(high, max(low, -delta)))
        dx, dy = shifts
        rendered[index] = _translate(frame, (dx, dy))
        previews[index] = (
            rendered[index]
            if preview is frame
            else _translate(preview, (round(dx * preview_scale), round(dy * preview_scale)))
        )


def _opaque_bbox(frame: Image.Image) -> tuple[int, int, int, int]:
    bbox = frame.getchannel("A").point(_OPAQUE_LUT).getbbox()
    if bbox is None:
        raise ValueError("frame has no foreground at alpha >= 24")
    return bbox


def _resize_rgba(frame: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Resample floating-point premultiplied color and alpha independently."""
    pixels = np.asarray(frame, dtype=np.float32) / 255
    alpha = pixels[:, :, 3]

    def resize(channel: np.ndarray) -> np.ndarray:
        return np.asarray(
            Image.fromarray(channel).resize(size, Image.Resampling.LANCZOS)
        )

    resized_alpha = np.clip(resize(alpha), 0, 1)
    premultiplied = np.stack(
        [resize(channel * alpha) for channel in pixels[:, :, :3].transpose(2, 0, 1)],
        axis=-1,
    )
    divisor = resized_alpha[:, :, None]
    rgb = np.divide(
        premultiplied, divisor, out=np.zeros_like(premultiplied),
        where=divisor >= 0.5 / 255,
    )
    channels = np.concatenate((np.clip(rgb, 0, 1), divisor), axis=-1)
    return Image.fromarray(np.rint(channels * 255).astype(np.uint8))


def feather_effect_edges(frame: Image.Image, widths: tuple[float, float]) -> Image.Image:
    """Fade truncated plate effects locally before crop and premultiplied resampling."""
    alpha = np.array(frame.getchannel("A"))
    for rows, fraction in ((alpha, widths[0]), (alpha.T, widths[1])):
        band = round(rows.shape[1] * fraction)
        if band == 0:
            continue
        t = np.linspace(0, 1, band, dtype=np.float32)
        fade = 1 - t * t * (3 - 2 * t)
        for edge in (rows, rows[:, ::-1]):
            touched = edge[:, 0] > 0
            if not touched.any():
                continue
            # Keep nearby opaque costume pixels when only a distant wisp hits the border.
            distance = cv2.distanceTransform((~touched).astype(np.uint8)[:, None], cv2.DIST_L2, 3)
            reach = np.clip(1 - distance / band, 0, 1)
            weight = reach * reach * (3 - 2 * reach)
            edge[:, :band] = np.rint(edge[:, :band] * (1 - weight * fade))
    result = frame.copy()
    result.putalpha(Image.fromarray(alpha))
    return result


def fit_end_pose(frame: Image.Image, index: int, fit: EndPoseFit) -> Image.Image:
    """Ease out a measured camera zoom about the plate center, before fixed-camera alignment."""
    if index <= fit.start_frame:
        return frame
    t = min((index - fit.start_frame) / (fit.settle_frame - fit.start_frame), 1.0)
    weight = t * t * (3 - 2 * t)
    scale = 1.0 + (fit.scale - 1.0) * weight
    x = frame.width * ((1.0 - scale) / 2 + fit.offset_x * weight)
    y = frame.height * ((1.0 - scale) / 2 + fit.offset_y * weight)
    left, top, right, bottom = _opaque_bbox(frame)
    if fit.rotation_degrees:
        theta = radians(fit.rotation_degrees * weight)
        a, b = scale * cos(theta), scale * sin(theta)
        cx, cy = frame.width / 2, frame.height / 2
        transform = np.array([
            [a, -b, cx * (1 - a) + cy * b + frame.width * fit.offset_x * weight],
            [b,  a, cy * (1 - a) - cx * b + frame.height * fit.offset_y * weight],
        ])
        corners = np.array([(x, y, 1) for x in (left, right) for y in (top, bottom)])
        mapped = corners @ transform.T
        if (mapped.min(axis=0) < 0).any() or (mapped.max(axis=0) > frame.size).any():
            raise ValueError(f"pose fit would clip the source bounds at frame {index}")
        inverse = cv2.invertAffineTransform(transform)
        return frame.transform(frame.size, Image.Transform.AFFINE, tuple(inverse.ravel()), resample=Image.Resampling.BICUBIC)
    if (left * scale + x < 0 or top * scale + y < 0
            or right * scale + x > frame.width or bottom * scale + y > frame.height):
        raise ValueError(f"end_pose_fit would clip the source foreground at frame {index}")
    return frame.transform(
        frame.size, Image.Transform.AFFINE, (1 / scale, 0, -x / scale, 0, 1 / scale, -y / scale),
        resample=Image.Resampling.BICUBIC,
    )


def align_overlay_action(
    frames: Iterable[Image.Image], cell_size: tuple[int, int], highres_size: tuple[int, int],
) -> AlignedAction:
    """Aspect-fit the full authored plate into the same fixed canvas for every frame."""
    def render(frame: Image.Image, size: tuple[int, int]) -> Image.Image:
        source_scale = min(cell_size[0] / frame.width, cell_size[1] / frame.height)
        output_scale = min(size[0] / cell_size[0], size[1] / cell_size[1])
        scale = source_scale * output_scale
        scaled_size = max(1, round(frame.width * scale)), max(1, round(frame.height * scale))
        offset = (size[0] - scaled_size[0]) // 2, (size[1] - scaled_size[1]) // 2
        output = Image.new("RGBA", size)
        output.paste(frame if scaled_size == frame.size else _resize_rgba(frame, scaled_size), offset)
        return output

    def reaches_edge(frame: Image.Image) -> bool:
        bounds = frame.getchannel("A").point(_OPAQUE_LUT).getbbox()
        if bounds is None:
            return False
        left, top, right, bottom = bounds
        return left == 0 or top == 0 or right == frame.width or bottom == frame.height

    native: list[Image.Image] = []
    previews: list[Image.Image] = []
    clipped_count = 0
    source_size = None
    for frame in frames:
        if source_size is not None and frame.size != source_size:
            raise ValueError("overlay frames must share the same source dimensions")
        source_size = frame.size
        cell = render(frame, cell_size)
        native.append(cell)
        previews.append(cell if highres_size == cell_size else render(frame, highres_size))
        clipped_count += reaches_edge(frame) or reaches_edge(cell)

    if not native:
        raise ValueError("overlay action has no frames")
    return AlignedAction(
        tuple(native), tuple(previews), StabilizationMetrics(0, 0, 0, clipped_count), True
    )


def _planted_foot_drift(frames: list[Image.Image], box: tuple[int, int, int, int]) -> tuple[float, float]:
    """Track the same load-bearing foot in the rendered native cells against frame zero."""
    w, h = frames[0].size
    x0, y0, x1, y1 = box
    if not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h):
        raise ValueError("projected planted_foot_region lies outside the native cell")
    margin = max(8, min(w, h) // 32)
    search = (max(0, x0 - margin), max(0, y0 - margin), min(w, x1 + margin), min(h, y1 + margin))

    template = _gray_patch(frames[0], (x0, y0, x1, y1))
    if min(template.shape) < 5 or template.std() < 4:
        raise ValueError("planted_foot_region must contain a textured contact landmark")

    def peak_offset(before: float, center: float, after: float) -> float:
        curvature = before - 2 * center + after
        return 0.5 * (before - after) / curvature if curvature < -1e-6 else 0.0

    positions = []
    for index, frame in enumerate(frames):
        scores = cv2.matchTemplate(_gray_patch(frame, search), template, cv2.TM_CCOEFF_NORMED)
        _, confidence, _, (x, y) = cv2.minMaxLoc(scores)
        if confidence < 0.75 or x == 0 or y == 0 or x == scores.shape[1] - 1 or y == scores.shape[0] - 1:
            raise ValueError(f"frame {index}: lost planted foot in the search band (NCC {confidence:.3f})")
        dx = peak_offset(scores[y, x - 1], scores[y, x], scores[y, x + 1])
        dy = peak_offset(scores[y - 1, x], scores[y, x], scores[y + 1, x])
        positions.append((x + dx, y + dy))
    drift = np.abs(np.asarray(positions) - positions[0]).max(axis=0)
    return float(drift[1]), float(drift[0])


class FrameAligner:
    """Use one idle/master geometry to register every action in the pack."""

    def __init__(
        self,
        reference: Image.Image,
        cell_size: tuple[int, int],
        highres_size: tuple[int, int],
        config: AlignConfig,
        *,
        envelope_frames: Iterable[Image.Image] = (),
    ) -> None:
        self.cell_size = cell_size
        self.highres_size = highres_size
        self.config = config
        self.reference_width = reference.width
        self.reference_height = reference.height
        self.reference_geometry = measure_geometry(reference)
        width, height = cell_size
        available_height = height - config.top_margin_px - config.bottom_margin_px
        self.anchor_x = (width - 1) / 2

        geometry = self.reference_geometry
        x0, y0, x1, y1 = geometry.bbox
        # Track union bbox in reference coordinates for fixed_camera zero-jitter crop
        union_x0, union_y0, union_x1, union_y1 = float(x0), float(y0), float(x1), float(y1)
        half_span = max(geometry.anchor_x - x0 + 0.5, x1 - geometry.anchor_x - 0.5)
        max_above_foot = geometry.footline_y - y0 + 0.5
        max_below_foot = y1 - geometry.footline_y - 0.5

        fixed_camera = config.mode == "fixed_camera"
        for env_frame in envelope_frames:
            norm_x = self.reference_width / env_frame.width
            norm_y = self.reference_height / env_frame.height
            if fixed_camera:
                # Fixed rendering maps every frame around the master anchor.
                ex0, ey0, ex1, ey1 = _opaque_bbox(env_frame)
            else:
                eg = measure_geometry(env_frame)
                ex0, ey0, ex1, ey1 = eg.bbox
                half_span = max(
                    half_span,
                    (eg.anchor_x - ex0 + 0.5) * norm_y,
                    (ex1 - eg.anchor_x - 0.5) * norm_y,
                )
            union_x0 = min(union_x0, ex0 * norm_x)
            union_y0 = min(union_y0, ey0 * norm_y)
            union_x1 = max(union_x1, ex1 * norm_x)
            union_y1 = max(union_y1, ey1 * norm_y)
            half_span = max(
                half_span,
                (geometry.anchor_x - ex0 * norm_x + 0.5),
                (ex1 * norm_x - geometry.anchor_x - 0.5),
            )
            max_above_foot = max(max_above_foot, (geometry.footline_y - ey0 * norm_y + 0.5))
            max_below_foot = max(max_below_foot, (ey1 * norm_y - geometry.footline_y - 0.5))

        half_width = width / 2 - config.side_margin_px
        if available_height <= 0 or half_width <= 0:
            raise ValueError("alignment margins must leave room inside the cell")
        total_env_height = max(geometry.height, max_above_foot + max_below_foot, union_y1 - union_y0)
        self.canonical_scale = min(
            available_height / total_env_height,
            half_width / half_span,
        )
        below_footline = max_below_foot * self.canonical_scale
        self.anchor_y = height - config.bottom_margin_px - below_footline - 0.5
        # Fixed crop box in reference pixel coordinates (used by fixed_camera mode)
        pad_ref = 6.0
        self.fixed_crop_ref = (
            max(0.0, union_x0 - pad_ref),
            max(0.0, union_y0 - pad_ref),
            min(float(self.reference_width), union_x1 + pad_ref),
            min(float(self.reference_height), union_y1 + pad_ref),
        )

    def _fixed_camera_layout(
        self, source_size: tuple[int, int], size: tuple[int, int],
    ) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
        """Return the source crop and its exact destination rectangle, including rounding."""
        width, height = size
        cell_width, cell_height = self.cell_size
        render_scale = min(width / cell_width, height / cell_height)
        source_w, source_h = source_size
        sx = source_w / self.reference_width
        sy = source_h / self.reference_height

        rx0, ry0, rx1, ry1 = self.fixed_crop_ref
        # Integer source crop in frame coordinates, identical for every frame of same resolution
        cx0 = max(0, int(np.floor(rx0 * sx)))
        cy0 = max(0, int(np.floor(ry0 * sy)))
        cx1 = min(source_w, int(np.ceil(rx1 * sx)))
        cy1 = min(source_h, int(np.ceil(ry1 * sy)))

        scale_x = self.canonical_scale * render_scale / sx
        scale_y = self.canonical_scale * render_scale / sy
        out_w = max(1, round((cx1 - cx0) * scale_x))
        out_h = max(1, round((cy1 - cy0) * scale_y))

        # Fixed destination top-left derived strictly from reference anchor (never per-frame bbox!)
        target_x = (width - 1) / 2.0
        target_y = (self.anchor_y + 0.5 - cell_height / 2.0) * render_scale + (height - 1) / 2.0
        ref_ax_in_crop = (self.reference_geometry.anchor_x - cx0 / sx) * self.canonical_scale * render_scale
        ref_ay_in_crop = (self.reference_geometry.footline_y - cy0 / sy) * self.canonical_scale * render_scale
        left = round(target_x - ref_ax_in_crop)
        top = round(target_y - ref_ay_in_crop)
        return (cx0, cy0, cx1, cy1), (left, top, left + out_w, top + out_h)

    def _render_fixed_camera(
        self, frame: Image.Image, size: tuple[int, int],
        source_bbox: tuple[int, int, int, int],
    ) -> tuple[Image.Image, bool]:
        """Map every frame with one identical crop and scale."""
        width, height = size
        crop_box, (left, top, right, bottom) = self._fixed_camera_layout(frame.size, size)
        cx0, cy0, cx1, cy1 = crop_box
        bx0, by0, bx1, by1 = source_bbox
        source_clipped = bx0 < cx0 or by0 < cy0 or bx1 > cx1 or by1 > cy1
        scaled = _resize_rgba(frame.crop(crop_box), (right - left, bottom - top))
        cell = Image.new("RGBA", size)
        cell.paste(scaled, (left, top))

        # Check before paste, which can hide pixels extending beyond the cell.
        bx0, by0, bx1, by1 = _opaque_bbox(scaled)
        clipped = (
            source_clipped or left + bx0 <= 0 or top + by0 <= 0
            or left + bx1 >= width or top + by1 >= height
        )
        return cell, clipped

    def align_action(
        self, frames: Iterable[Image.Image], *, allow_vertical_motion: bool = False,
        planted_foot_region: NormalizedRegion | None = None,
        stabilize_body_motion: bool = False, moving_body: bool = False,
    ) -> AlignedAction:
        rendered: list[Image.Image] = []
        previews: list[Image.Image] = []
        measurements: list[FrameGeometry] = []
        clipped_count = 0
        use_fixed = self.config.mode == "fixed_camera"
        contact_box = None
        if planted_foot_region is not None and (
            not use_fixed or allow_vertical_motion or stabilize_body_motion
        ):
            raise ValueError("planted_foot_region requires a grounded fixed-camera action")

        def _align_one(index: int, frame: Image.Image):
            try:
                c_box = None
                if use_fixed:
                    source_bbox = _opaque_bbox(frame)
                    cell, clipped = self._render_fixed_camera(frame, self.cell_size, source_bbox)
                    preview = (
                        cell
                        if self.highres_size == self.cell_size
                        else self._render_fixed_camera(frame, self.highres_size, source_bbox)[0]
                    )
                    if index == 0 and planted_foot_region is not None:
                        src, dst = self._fixed_camera_layout(frame.size, self.cell_size)
                        sx = (dst[2] - dst[0]) / (src[2] - src[0])
                        sy = (dst[3] - dst[1]) / (src[3] - src[1])
                        x0, y0, x1, y1 = planted_foot_region
                        c_box = (
                            round(dst[0] + (x0 * frame.width - src[0]) * sx),
                            round(dst[1] + (y0 * frame.height - src[1]) * sy),
                            round(dst[0] + (x1 * frame.width - src[0]) * sx),
                            round(dst[1] + (y1 * frame.height - src[1]) * sy),
                        )
                else:
                    geometry = measure_geometry(frame)
                    scale = self._scale(frame.height, geometry.height, allow_vertical_motion)
                    if allow_vertical_motion:
                        origin_y = self.anchor_y - self.reference_geometry.footline_y * self.canonical_scale
                        target_y = origin_y + geometry.footline_y * scale
                    else:
                        target_y = self.anchor_y
                    cell, clipped = self._render(
                        frame, self.cell_size, scale, target_y, allow_vertical_motion,
                    )
                    preview = (
                        cell
                        if self.highres_size == self.cell_size
                        else self._render(
                            frame, self.highres_size, scale, target_y, allow_vertical_motion,
                        )[0]
                    )
                geom = measure_geometry(cell)
            except ValueError as exc:
                raise ValueError(f"frame {index}: {exc}") from exc
            return cell, preview, geom, clipped, c_box

        workers = min(8, max(1, os.cpu_count() or 1))
        batch_limit = workers * 2
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = []
            for index, frame in enumerate(frames):
                # The producer can close a lazy image when iteration advances.
                pending.append(pool.submit(_align_one, index, frame.copy()))
                if len(pending) >= batch_limit:
                    cell, preview, geom, clipped, c_box = pending.pop(0).result()
                    if c_box is not None:
                        contact_box = c_box
                    rendered.append(cell)
                    previews.append(preview)
                    measurements.append(geom)
                    clipped_count += clipped
            for fut in pending:
                cell, preview, geom, clipped, c_box = fut.result()
                if c_box is not None:
                    contact_box = c_box
                rendered.append(cell)
                previews.append(preview)
                measurements.append(geom)
                clipped_count += clipped

        if not measurements:
            raise ValueError("action has no frames")
        if stabilize_body_motion:
            _stabilize_body_motion(rendered, previews)
            measurements = [measure_geometry(frame) for frame in rendered]
        areas = np.array([item.area for item in measurements], dtype=np.float64)

        if contact_box is not None:
            foot_drift, anchor_x_drift = _planted_foot_drift(rendered, contact_box)
        elif allow_vertical_motion or moving_body or stabilize_body_motion:
            footlines = [item.footline_y for item in measurements]
            anchors = [item.anchor_x for item in measurements]
            foot_drift = max(footlines) - min(footlines)
            anchor_x_drift = max(anchors) - min(anchors)
        elif use_fixed and len(rendered) > 1:
            # Measure true rigid body/boot drift via Hann-windowed phase correlation on the
            # highres preview's matte-composited center boot band, scaled into cell pixel units.
            probe_frames = previews if previews and previews[0].height >= rendered[0].height else rendered
            ph, pw = probe_frames[0].height, probe_frames[0].width
            probe_to_cell = max(rendered[0].width / pw, rendered[0].height / ph)
            y_lo, y_hi = int(ph * 0.78), int(ph * 0.97)
            x_lo, x_hi = int(pw * 0.40), int(pw * 0.60)
            roi_h, roi_w = max(8, y_hi - y_lo), max(8, x_hi - x_lo)
            hann = cv2.createHanningWindow((roi_w, roi_h), cv2.CV_32F)

            def _boot_gray(img: Image.Image) -> np.ndarray:
                rgba = np.asarray(img, dtype=np.float32)[y_lo:y_hi, x_lo:x_hi]
                a = rgba[:, :, 3:4] / 255.0
                comp = rgba[:, :, :3] * a + 128.0 * (1.0 - a)
                return (0.299 * comp[:, :, 0] + 0.587 * comp[:, :, 1] + 0.114 * comp[:, :, 2]).astype(np.float32)

            # Window a fresh array once per frame. OpenCV can apply the supplied
            # window in place when its FFT does not need to pad the input.
            ref_gray = _boot_gray(probe_frames[0]) * hann
            # OpenCV centers odd-sized FFTs at a half pixel, even for identical inputs.
            (ref_dx, ref_dy), _ = cv2.phaseCorrelate(ref_gray, ref_gray)
            max_dx, max_dy = 0.0, 0.0
            for probe_img in probe_frames[1:]:
                g = _boot_gray(probe_img) * hann
                (dx, dy), _ = cv2.phaseCorrelate(ref_gray, g)
                max_dx = max(max_dx, abs(float(dx - ref_dx)) * probe_to_cell)
                max_dy = max(max_dy, abs(float(dy - ref_dy)) * probe_to_cell)
            foot_drift = max_dy
            anchor_x_drift = max_dx
        else:
            foot_drift = max(abs(item.footline_y - self.anchor_y) for item in measurements)
            anchor_x_drift = max(abs(item.anchor_x - self.anchor_x) for item in measurements)

        metrics = StabilizationMetrics(
            max_footline_drift_px=foot_drift,
            max_anchor_x_drift_px=anchor_x_drift,
            area_cv=float(areas.std() / areas.mean()),
            edge_clipped_frames=clipped_count,
        )
        return AlignedAction(
            tuple(rendered), tuple(previews), metrics, allow_vertical_motion, stabilize_body_motion
        )

    def align_wide_action(
        self,
        frames: Iterable[Image.Image],
        wide_cell_size: tuple[int, int],
        *,
        allow_vertical_motion: bool = True,
        stabilize_body_motion: bool = False,
        moving_body: bool = False,
        anchor_bottom_pad_px: int = 0,
    ) -> AlignedAction:
        """Register a wide-canvas spell action at exact 1:1 canonical body scale & stationary feet anchor."""
        wide_w, wide_h = wide_cell_size
        normal_w, normal_h = self.cell_size
        if wide_w < 1 or wide_h < 1:
            raise ValueError("wide_cell_size must be positive")

        preview_scale = min(
            self.highres_size[0] / normal_w,
            self.highres_size[1] / normal_h,
        )
        preview_size = (
            max(1, round(wide_w * preview_scale)),
            max(1, round(wide_h * preview_scale)),
        )

        rendered: list[Image.Image] = []
        previews: list[Image.Image] = []
        measurements: list[FrameGeometry] = []
        clipped_count = 0
        src_w = src_h = out_w = out_h = left = top = p_out_w = p_out_h = p_left = p_top = 0

        def _render_wide_one(frame: Image.Image):
            scaled = _resize_rgba(frame, (out_w, out_h))
            bx0, by0, bx1, by1 = _opaque_bbox(scaled)
            clipped = (
                left + bx0 <= 0
                or top + by0 <= 0
                or left + bx1 >= wide_w
                or top + by1 >= wide_h
            )
            cell = Image.new("RGBA", wide_cell_size)
            cell.paste(scaled, (left, top))

            if preview_size == wide_cell_size:
                preview = cell
            else:
                p_scaled = _resize_rgba(frame, (p_out_w, p_out_h))
                preview = Image.new("RGBA", preview_size)
                preview.paste(p_scaled, (p_left, p_top))
            return cell, preview, measure_geometry(cell), int(clipped)

        workers = min(8, max(1, os.cpu_count() or 1))
        batch_limit = workers * 2
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = []
            for index, frame in enumerate(frames):
                if index == 0:
                    # Frame 0 carries the clean standing master pose (before spell eruption).
                    # Lock uniform scale strictly to canonical standing body height, and lock
                    # feet to the exact same offset above anchorY as idle so PetWindow has 0px jump.
                    f0_geom = measure_geometry(frame)
                    canonical_body_h = self.reference_geometry.height * self.canonical_scale
                    wide_scale = canonical_body_h / max(1, f0_geom.height)

                    # Anchor alignment: pet.json writes anchorX = cw // 2, anchorY = ch - bottom_margin_px - anchor_bottom_pad_px.
                    # Preserve exact delta between (anchorX, anchorY) and (self.anchor_x, self.anchor_y).
                    target_x = (wide_w // 2) - (normal_w // 2 - self.anchor_x)
                    target_y = (wide_h - self.config.bottom_margin_px - anchor_bottom_pad_px) - (
                        (normal_h - self.config.bottom_margin_px) - self.anchor_y
                    )

                    src_w, src_h = frame.size
                    out_w = max(1, round(src_w * wide_scale))
                    out_h = max(1, round(src_h * wide_scale))
                    left = round(target_x - f0_geom.anchor_x * wide_scale)
                    top = round(target_y - f0_geom.footline_y * wide_scale)

                    p_out_w = max(1, round(src_w * wide_scale * preview_scale))
                    p_out_h = max(1, round(src_h * wide_scale * preview_scale))
                    p_left = round(left * preview_scale)
                    p_top = round(top * preview_scale)
                elif frame.size != (src_w, src_h):
                    raise ValueError(f"frame {index}: wide action frames must share the same source dimensions")
                # Detach pixels before the producer can close the source image.
                pending.append(pool.submit(_render_wide_one, frame.copy()))
                if len(pending) >= batch_limit:
                    cell, preview, geom, clipped = pending.pop(0).result()
                    rendered.append(cell)
                    previews.append(preview)
                    measurements.append(geom)
                    clipped_count += clipped
            for fut in pending:
                cell, preview, geom, clipped = fut.result()
                rendered.append(cell)
                previews.append(preview)
                measurements.append(geom)
                clipped_count += clipped

        if not rendered:
            raise ValueError("wide action has no frames")

        if stabilize_body_motion:
            _stabilize_body_motion(rendered, previews)
            measurements = [measure_geometry(frame) for frame in rendered]

        areas = np.array([item.area for item in measurements], dtype=np.float64)
        footlines = [item.footline_y for item in measurements]
        anchors = [item.anchor_x for item in measurements]
        metrics = StabilizationMetrics(
            max_footline_drift_px=max(footlines) - min(footlines),
            max_anchor_x_drift_px=max(anchors) - min(anchors),
            area_cv=float(areas.std() / max(areas.mean(), 1e-6)),
            edge_clipped_frames=clipped_count,
        )
        return AlignedAction(
            tuple(rendered),
            tuple(previews),
            metrics,
            allow_vertical_motion,
            stabilize_body_motion,
        )

    def _scale(self, canvas_height: int, body_height: int, vertical_motion: bool) -> float:
        # Source videos can be a different resolution from the master image.
        base_scale = self.canonical_scale * self.reference_height / canvas_height
        if vertical_motion or not self.config.height_drift_correction:
            return base_scale
        correction = self.reference_geometry.height * self.canonical_scale / (
            body_height * base_scale
        )
        limit = self.config.max_scale_adjustment
        return base_scale * min(1 + limit, max(1 - limit, correction))

    def _render(
        self,
        frame: Image.Image,
        size: tuple[int, int],
        scale: float,
        target_y: float,
        vertical_motion: bool,
    ) -> tuple[Image.Image, bool]:
        width, height = size
        cell_width, cell_height = self.cell_size
        render_scale = min(width / cell_width, height / cell_height)
        target_x = (width - 1) / 2
        target_y = (target_y + 0.5 - cell_height / 2) * render_scale + (height - 1) / 2

        bounds = frame.getchannel("A").getbbox()
        if bounds is None:
            raise ValueError("frame has no alpha content")
        # Preserve transparent support for LANCZOS while limiting the working crop.
        x0, y0, x1, y1 = bounds
        padding = max(3, int(np.ceil(3 / (scale * render_scale))))
        crop = frame.crop((x0 - padding, y0 - padding, x1 + padding, y1 + padding))
        scaled = _resize_rgba(
            crop,
            (
                max(1, round(crop.width * scale * render_scale)),
                max(1, round(crop.height * scale * render_scale)),
            ),
        )
        geometry = measure_geometry(scaled)
        left = round(target_x - geometry.anchor_x)
        top = round(target_y - geometry.footline_y)
        if vertical_motion:
            # Use the unchanged source-to-cell translation even if sampling the
            # silhouette changes its measured percentile by a fraction of a pixel.
            measured_y = (measure_geometry(frame).footline_y - y0 + padding + 0.5)
            scaled_y = measured_y * scaled.height / crop.height - 0.5
            top = round(target_y - scaled_y)

        bx0, by0, bx1, by1 = geometry.bbox
        clipped = (
            left + bx0 <= 0 or top + by0 <= 0
            or left + bx1 >= width or top + by1 >= height
        )
        cell = Image.new("RGBA", size)
        cell.paste(scaled, (left, top))
        return cell, clipped
