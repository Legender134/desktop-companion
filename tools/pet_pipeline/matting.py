"""Neural body matting and optical effect recovery on uniform studio plates."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

from .spec import MattingConfig, NormalizedRegion

_SESSIONS: dict[str, Any] = {}
_BIREFNET_MODEL = "birefnet-hr-matting"


class _BiRefNetGpuClient:
    """Share one CUDA model across frames and serialize its request/response pipe."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None

    def _worker(self) -> subprocess.Popen[str]:
        if self._process is not None and self._process.poll() is not None:
            self._stop()
        if self._process is None:
            python = os.environ.get(
                "PET_MATTING_GPU_PYTHON", str(Path.home() / '.venvs/pet-matting-gpu/Scripts/python.exe')
            )
            self._process = subprocess.Popen(
                [python, "-u", str(Path(__file__).with_name("_birefnet_gpu_worker.py"))],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
            )
        return self._process

    def predict(self, frame: Image.Image) -> np.ndarray:
        with self._lock, tempfile.TemporaryDirectory(prefix="pet-birefnet-") as directory:
            input_path = Path(directory) / "frame.png"
            alpha_path = Path(directory) / "alpha.png"
            rgb = frame if frame.mode == "RGB" else frame.convert("RGB")
            rgb.save(input_path, compress_level=1)
            process = self._worker()
            assert process.stdin is not None and process.stdout is not None
            request = {"input_path": str(input_path), "alpha_path": str(alpha_path)}
            try:
                process.stdin.write(json.dumps(request) + "\n")
                process.stdin.flush()
                line = process.stdout.readline()
                if not line:
                    raise EOFError("worker closed stdout")
                reply = json.loads(line)
            except (OSError, EOFError, ValueError) as exc:
                self._stop()
                raise RuntimeError(f"BiRefNet GPU worker communication failed: {exc}. See worker stderr.") from exc
            if not reply["ok"]:
                raise RuntimeError(f"BiRefNet GPU prediction failed: {reply['error']}")
            with Image.open(alpha_path) as alpha:
                if alpha.mode != "L" or alpha.size != frame.size:
                    raise ValueError(f"Unexpected BiRefNet mask: {alpha.mode} {alpha.size} for {frame.size}")
                return np.array(alpha)

    def _stop(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            with process:
                try:
                    process.communicate('{"cmd":"quit"}\n', timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()

    def close(self) -> None:
        with self._lock:
            self._stop()


_birefnet_client = _BiRefNetGpuClient()
atexit.register(_birefnet_client.close)


def _predict_birefnet_alpha(frame: Image.Image) -> np.ndarray:
    return _birefnet_client.predict(frame)


def _get_session(model_name: str) -> Any:
    if model_name not in _SESSIONS:
        import onnxruntime as ort
        from rembg import new_session

        available = set(ort.get_available_providers())
        preferred = [
            p
            for p in ("DmlExecutionProvider", "CUDAExecutionProvider", "CPUExecutionProvider")
            if p in available
        ]
        _SESSIONS[model_name] = (
            new_session(model_name, providers=preferred) if preferred else new_session(model_name)
        )
    return _SESSIONS[model_name]


def sample_corner_bg(rgb: np.ndarray, patch: int = 16) -> np.ndarray:
    h, w, _ = rgb.shape
    p = max(4, min(patch, h // 10, w // 10))
    corners = np.concatenate(
        [
            rgb[:p, :p].reshape(-1, 3),
            rgb[:p, w - p :].reshape(-1, 3),
            rgb[h - p :, :p].reshape(-1, 3),
            rgb[h - p :, w - p :].reshape(-1, 3),
        ],
        axis=0,
    )
    return np.median(corners, axis=0).astype(np.float32)


def compose_birefnet_matte(
    rgb_img: Image.Image,
    body_alpha: np.ndarray,
    *,
    bg_rgb: np.ndarray | None = None,
    rescue_optical_fx: bool = False,
    corner_zero_px: int = 4,
) -> Image.Image:
    """Recover straight RGBA from a BiRefNet body mask and its source plate."""
    rgb = np.asarray(rgb_img if rgb_img.mode == "RGB" else rgb_img.convert("RGB"), dtype=np.float32)
    bg = bg_rgb if bg_rgb is not None else sample_corner_bg(rgb)
    if body_alpha.shape != rgb.shape[:2]:
        raise ValueError(f"BiRefNet mask shape {body_alpha.shape} does not match plate {rgb.shape[:2]}")
    a_body = body_alpha.astype(np.float32)
    if np.issubdtype(body_alpha.dtype, np.integer):
        a_body /= 255.0
    np.clip(a_body, 0.0, 1.0, out=a_body)

    fg_rgb = rgb.copy()
    edge = (a_body > 0.02) & (a_body < 0.96)
    edge_alpha = a_body[edge, None]
    fg_rgb[edge] = np.clip(
        (rgb[edge] - (1.0 - edge_alpha) * bg) / np.maximum(edge_alpha, 0.12), 0.0, 255.0
    )
    delta = rgb - bg
    dist_bg = np.linalg.norm(delta, axis=2)
    a_clean = np.where(a_body < 0.025, 0.0, a_body)
    faint_haze = (a_clean < 0.35) & (dist_bg < 14.0)
    a_clean[faint_haze] *= np.clip((dist_bg[faint_haze] - 6.0) / 8.0, 0.0, 1.0)

    if rescue_optical_fx:
        highest, lowest = delta.max(axis=2), delta.min(axis=2)
        brightening, darkening = np.maximum(highest, 0.0), np.maximum(-lowest, 0.0)
        spread = highest - lowest
        headroom, footroom = np.maximum(255.0 - bg, 1.0), np.maximum(bg, 1.0)
        light = brightening > darkening
        light_conf = np.clip((brightening - 10.0) / 12.0, 0.0, 1.0)
        least_a = np.clip(np.maximum(delta / headroom, -delta / footroom).max(axis=2), 0.0, 1.0)
        a_light = least_a * light_conf
        is_prop = (~light) & (darkening > 14.0) & ((spread >= 20.0) | (darkening >= 48.0))
        prop_conf = np.clip((np.maximum(spread - 12.0, darkening - 28.0) - 8.0) / 16.0, 0.0, 1.0)
        a_prop = np.where(is_prop, np.maximum(least_a, prop_conf), 0.0)
        a_fx_raw = np.where(light, a_light, a_prop)

        area_scale = (rgb.shape[0] / 1440.0) ** 2
        candidates = (a_fx_raw > 0).astype(np.uint8)
        count, labels, stats, _ = cv2.connectedComponentsWithStats(candidates, connectivity=8)
        sparkle = light & (brightening >= 38.0)
        sparkle_count = np.bincount(labels[sparkle], minlength=count)
        min_area = max(12, round(24 * area_scale))
        min_sparkles = max(2, round(5 * area_scale))
        keep = (stats[:, cv2.CC_STAT_AREA] >= min_area) | (sparkle_count >= min_sparkles)
        keep[0] = False
        a_fx = np.where(keep[labels], a_fx_raw, 0.0)

        # A winning light uses its physical coverage for color, even when faint.
        # Keeping the body on ties preserves fully covered cloth, hair and skin.
        use_fx = a_fx > a_clean
        fx_color_a = np.maximum(np.where(light, least_a, a_fx), 1.0 / 255.0)
        fg_rgb[use_fx] = np.clip(bg + delta[use_fx] / fx_color_a[use_fx, None], 0.0, 255.0)
        np.maximum(a_clean, a_fx, out=a_clean)

    rgba = np.empty((*a_clean.shape, 4), dtype=np.uint8)
    rgba[:, :, :3] = np.rint(fg_rgb)
    rgba[:, :, 3] = np.rint(255.0 * a_clean)
    rgba[rgba[:, :, 3] == 0] = 0
    if corner_zero_px > 0:
        c = corner_zero_px
        rgba[:c, :c] = rgba[:c, -c:] = rgba[-c:, :c] = rgba[-c:, -c:] = 0
    return Image.fromarray(rgba)


def extract_additive_black(frame: Image.Image) -> Image.Image:
    """Recover straight alpha while preserving every color channel over black."""
    rgb = np.asarray(frame.convert("RGB"), dtype=np.float32)
    alpha = rgb.max(axis=2)
    peak = alpha[:, :, None]
    straight = np.divide(rgb * 255, peak, out=np.zeros_like(rgb), where=peak > 0)
    return Image.fromarray(np.rint(np.dstack((straight, alpha))).astype(np.uint8))


def _cosmic_domain_vignette(height: int, width: int) -> np.ndarray:
    """Soft rounded-superellipse full-bleed mask: 1.0 over inner ~86%, 0.0 on outer 4px rim."""
    yy = np.linspace(-1.0, 1.0, height, dtype=np.float32)[:, None]
    xx = np.linspace(-1.0, 1.0, width, dtype=np.float32)[None, :]
    # Leave a strict 4px zero border so reaches_edge() is guaranteed False (zero hard clipping)
    sx = max(0.5, (width - 8) / width)
    sy = max(0.5, (height - 8) / height)
    # p=6 superellipse keeps almost the entire 16:9 cosmic background intact while softening corners
    dist = np.power(np.power(np.abs(xx / sx), 6.0) + np.power(np.abs(yy / sy), 6.0), 1.0 / 6.0)
    t = np.clip((1.0 - dist) / 0.14, 0.0, 1.0)
    mask = t * t * (3.0 - 2.0 * t)
    mask[:4, :] = 0.0
    mask[-4:, :] = 0.0
    mask[:, :4] = 0.0
    mask[:, -4:] = 0.0
    return mask


def _border_stats(rgb: np.ndarray, studio_gray: np.ndarray) -> tuple[float, float]:
    b = 20
    border = np.concatenate(
        [rgb[:b].reshape(-1, 3), rgb[-b:].reshape(-1, 3), rgb[:, :b].reshape(-1, 3), rgb[:, -b:].reshape(-1, 3)],
        axis=0,
    )
    return float(np.abs(border - studio_gray).mean()), float(border.std())


def extract_cosmic_domain(
    frame: Image.Image,
    *,
    studio_gray: np.ndarray,
    config: MattingConfig,
    vignette: np.ndarray | None = None,
) -> Image.Image:
    """Preserve full-frame cosmic domain scenes with a soft outer edge while using BiRefNet on studio-gray transitions."""
    rgb_img = frame.convert("RGB")
    rgb = np.asarray(rgb_img, dtype=np.float32)
    h, w = rgb.shape[:2]
    vig = vignette if (vignette is not None and vignette.shape == (h, w)) else _cosmic_domain_vignette(h, w)

    b_dist, b_std = _border_stats(rgb, studio_gray)
    border_energy = 0.65 * b_dist + 0.55 * b_std
    t = float(np.clip((border_energy - 7.5) / 24.0, 0.0, 1.0))
    domain_mix = t * t * (3.0 - 2.0 * t)

    if domain_mix >= 0.99:
        alpha_u8 = np.rint(vig * 255.0).clip(0, 255).astype(np.uint8)
        return Image.fromarray(np.dstack((rgb.astype(np.uint8), alpha_u8)))

    if config.model_name == _BIREFNET_MODEL:
        subj = compose_birefnet_matte(
            rgb_img,
            _predict_birefnet_alpha(rgb_img),
            bg_rgb=studio_gray,
            rescue_optical_fx=True,
            corner_zero_px=config.corner_zero_px,
        )
    else:
        subj = matte_frame(rgb_img, config, bg_rgb=studio_gray)
    subj_rgba = np.asarray(subj.convert("RGBA"), dtype=np.float32)
    # Enforce 4px clean zero rim so even studio-gray frames never trigger reaches_edge
    subj_rgba[:4, :, 3] = subj_rgba[-4:, :, 3] = subj_rgba[:, :4, 3] = subj_rgba[:, -4:, 3] = 0.0

    if domain_mix <= 0.01:
        return Image.fromarray(np.rint(subj_rgba).clip(0, 255).astype(np.uint8))

    # Smooth blooming/dissolving transition between transparent character and full-frame cosmic nebula
    gray_diff = np.abs(rgb - studio_gray[None, None, :]).max(axis=2)
    nt = np.clip((gray_diff - 12.0) / 34.0, 0.0, 1.0)
    non_gray = nt * nt * (3.0 - 2.0 * nt)
    # As domain_mix approaches 1, fill even dim cosmic voids cleanly so the full domain locks smoothly
    domain_fill = np.maximum(non_gray, np.clip((domain_mix - 0.55) / 0.45, 0.0, 1.0))
    cosmic_a = domain_fill * vig * domain_mix
    subj_a = subj_rgba[:, :, 3] / 255.0

    out_a = np.maximum(subj_a, cosmic_a)
    # Blend RGB toward raw cosmic plate wherever cosmic_a contributes
    w_cos = np.clip(cosmic_a / np.maximum(out_a, 1e-4), 0.0, 1.0) * domain_mix
    out_rgb = subj_rgba[:, :, :3] * (1.0 - w_cos[:, :, None]) + rgb * w_cos[:, :, None]
    out = np.dstack((out_rgb, out_a * 255.0))
    return Image.fromarray(np.rint(out).clip(0, 255).astype(np.uint8))


def matte_frame(
    frame: Image.Image,
    config: MattingConfig,
    *,
    bg_rgb: np.ndarray | None = None,
) -> Image.Image:
    if config.model_name == _BIREFNET_MODEL:
        return compose_birefnet_matte(
            frame, _predict_birefnet_alpha(frame), bg_rgb=bg_rgb, corner_zero_px=config.corner_zero_px
        )

    from rembg import remove

    rgb_img = frame.convert("RGB")
    rgb = np.asarray(rgb_img, dtype=np.float32)
    bg = bg_rgb if bg_rgb is not None else sample_corner_bg(rgb)

    session = _get_session(config.model_name)
    mask_img = remove(rgb_img, session=session, only_mask=True)
    alpha = np.asarray(mask_img.convert("L"), dtype=np.float32)

    # Color distance to sampled uniform background
    dist = np.linalg.norm(rgb - bg[None, None, :], axis=-1)

    # Remove faint background haze/halo in semi-transparent zones
    alpha[alpha < config.alpha_floor] = 0.0
    bg_bleed = (alpha < config.bg_semi_alpha_cap) & (dist < config.bg_color_tol)
    # Softly attenuate pixels that are both semi-transparent and close to BG color
    soft_factor = np.clip((dist - config.bg_color_tol * 0.45) / max(1.0, config.bg_color_tol * 0.55), 0.0, 1.0)
    alpha = np.where(bg_bleed, alpha * soft_factor, alpha)
    alpha[alpha < config.alpha_floor] = 0.0

    # Connected-component cleanup to eliminate isolated dust specks
    binary = (alpha >= config.alpha_floor).astype(np.uint8)
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(binary, connectivity=8)
    total_fg = int(binary.sum())
    if num_labels > 2 and total_fg > 0:
        min_area = max(16, int(total_fg * config.min_component_area_ratio))
        keep = np.zeros(num_labels, dtype=bool)
        for label_id in range(1, num_labels):
            if stats[label_id, cv2.CC_STAT_AREA] >= min_area:
                keep[label_id] = True
        alpha = np.where(keep[labels], alpha, 0.0)

    # Un-premultiply / decontaminate semi-transparent edges against uniform BG color
    a_norm = np.clip(alpha / 255.0, 0.0, 1.0)
    semi = (a_norm > 0.04) & (a_norm < 0.96)
    out_rgb = rgb.copy()
    if config.despill_strength > 0 and np.any(semi):
        a_safe = np.maximum(a_norm[semi, None], 0.18)
        recovered = (rgb[semi] - (1.0 - a_norm[semi, None]) * bg[None, :]) / a_safe
        recovered = np.clip(recovered, 0.0, 255.0)
        w = config.despill_strength * (1.0 - a_norm[semi, None])
        out_rgb[semi] = rgb[semi] * (1.0 - w) + recovered * w

    out_rgb[alpha == 0] = 0.0

    # Strictly zero 4 corners for desktop transparency gate
    c = max(1, config.corner_zero_px)
    alpha[:c, :c] = 0.0
    alpha[:c, -c:] = 0.0
    alpha[-c:, :c] = 0.0
    alpha[-c:, -c:] = 0.0

    rgba = np.dstack(
        [
            np.clip(np.rint(out_rgb), 0, 255).astype(np.uint8),
            np.clip(np.rint(alpha), 0, 255).astype(np.uint8),
        ]
    )
    return Image.fromarray(rgba, mode="RGBA")


def apply_detached_fx_rescue(
    rgb_img: Image.Image,
    matted_rgba: Image.Image,
    *,
    bg_rgb: np.ndarray | None = None,
    lo_tol: float = 18.0,
    hi_tol: float = 46.0,
    min_fx_area_px: int = 48,
    corner_zero_px: int = 4,
) -> Image.Image:
    """Rescue detached floating props (bells, swords, talismans) and luminous VFX
    on flat uniform backdrops where neural portrait matting may drop detached islands."""
    rgb = np.asarray(rgb_img.convert("RGB"), dtype=np.float32)
    rgba = np.asarray(matted_rgba.convert("RGBA"), dtype=np.float32)
    bg = bg_rgb if bg_rgb is not None else sample_corner_bg(rgb)

    dist = np.linalg.norm(rgb - bg[None, None, :], axis=-1)
    rescue = np.clip((dist - lo_tol) / max(1.0, hi_tol - lo_tol), 0.0, 1.0) * 255.0
    rescue[rescue < 10.0] = 0.0

    # Remove tiny isolated compression specks while preserving floating props & starlight motes
    binary = (rescue >= 10.0).astype(np.uint8)
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(binary, connectivity=8)
    if num_labels > 1:
        keep = np.zeros(num_labels, dtype=bool)
        for label_id in range(1, num_labels):
            if stats[label_id, cv2.CC_STAT_AREA] >= min_fx_area_px:
                keep[label_id] = True
        rescue = np.where(keep[labels], rescue, 0.0)

    base_alpha = rgba[:, :, 3]
    added = rescue > base_alpha
    if not np.any(added):
        return matted_rgba

    out_alpha = np.maximum(base_alpha, rescue)
    out_rgb = rgba[:, :, :3].copy()

    # Un-premultiply uniform backdrop out of newly rescued translucent glow/prop pixels
    a_norm = np.clip(out_alpha / 255.0, 0.0, 1.0)
    a_safe = np.maximum(a_norm[added, None], 0.16)
    recovered = np.clip((rgb[added] - (1.0 - a_norm[added, None]) * bg[None, :]) / a_safe, 0.0, 255.0)
    out_rgb[added] = recovered
    out_rgb[out_alpha == 0] = 0.0

    c = max(1, corner_zero_px)
    out_alpha[:c, :c] = 0.0
    out_alpha[:c, -c:] = 0.0
    out_alpha[-c:, :c] = 0.0
    out_alpha[-c:, -c:] = 0.0

    merged = np.dstack(
        [
            np.clip(np.rint(out_rgb), 0, 255).astype(np.uint8),
            np.clip(np.rint(out_alpha), 0, 255).astype(np.uint8),
        ]
    )
    return Image.fromarray(merged, mode="RGBA")


def _closed_optical_loops(
    bright: np.ndarray, backdrop: np.ndarray, neural_backdrop: np.ndarray
) -> np.ndarray:
    """Find narrow bright rims with source backdrop inside and outside."""
    contours, hierarchy = cv2.findContours(bright, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    loops = np.zeros_like(bright)
    if hierarchy is None:
        return loops.astype(bool)

    height, width = bright.shape
    for index, contour in enumerate(contours):
        if hierarchy[0, index, 3] < 0:
            continue
        x, y, w, h = cv2.boundingRect(contour)
        if min(w, h) < 4 or not np.any(neural_backdrop[y:y + h, x:x + w]):
            continue
        reach = max(3, round(min(w, h) * 0.32))
        left, top = max(0, x - reach), max(0, y - reach)
        columns = slice(left, min(width, x + w + reach))
        rows = slice(top, min(height, y + h + reach))
        hole = np.zeros_like(bright[rows, columns])
        cv2.drawContours(hole, [contour], 0, 1, cv2.FILLED, offset=(-left, -top))
        inner = hole.astype(bool)
        if np.count_nonzero(inner & neural_backdrop[rows, columns]) < 0.25 * np.count_nonzero(inner):
            continue
        distance = cv2.distanceTransform(1 - hole, cv2.DIST_L2, 5)
        band = ~inner & (distance <= reach)
        if np.count_nonzero(band & backdrop[rows, columns]) < 0.18 * np.count_nonzero(band):
            continue
        loops[rows, columns] |= (distance <= reach) & (inner | (bright[rows, columns] > 0))
    return loops.astype(bool)


def _near_pigment_family(anchors: np.ndarray, family: np.ndarray) -> np.ndarray:
    """Find nearby opaque support with the same darkest delta channel."""
    height, width = anchors.shape
    scale = min(1.0, 1440 / max(height, width))
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    short_side = min(size)
    radius = max(2, round(short_side * 0.0037))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1,) * 2)
    supported = np.zeros_like(anchors)
    for channel in range(3):
        channel_family = family == channel
        samples = cv2.resize((anchors & channel_family).astype(np.uint8), size, interpolation=cv2.INTER_NEAREST)
        samples = cv2.morphologyEx(samples, cv2.MORPH_OPEN, kernel)
        nearby = cv2.distanceTransform(1 - samples, cv2.DIST_L2, 5) <= short_side * 0.15
        full_size = cv2.resize(nearby.astype(np.uint8), (width, height), interpolation=cv2.INTER_NEAREST)
        supported |= channel_family & full_size.astype(bool)
    return supported


def apply_optical_fx_rescue(
    rgb_img: Image.Image,
    matted_rgba: Image.Image,
    *,
    bg_rgb: np.ndarray | None = None,
    signal_lo: float = 8.0,
    signal_hi: float = 20.0,
    min_fx_area_at_1440: int = 20,
    corner_zero_px: int = 4,
    luminous_glow_clean: bool = False,
    opaque_glow_regions: tuple[NormalizedRegion, ...] = (),
) -> Image.Image:
    """Recover straight-alpha light and detached material from a studio plate."""
    rgb = np.asarray(rgb_img if rgb_img.mode == "RGB" else rgb_img.convert("RGB"))
    matte = matted_rgba if matted_rgba.mode == "RGBA" else matted_rgba.convert("RGBA")
    base_alpha = np.asarray(matte)[:, :, 3]
    bg = bg_rgb if bg_rgb is not None else sample_corner_bg(rgb)
    height, width = base_alpha.shape

    # Bound multi-channel float color math to row blocks. Spatial support
    # uses byte masks and single-channel distances.
    blocks = [slice(y, y + 128) for y in range(0, height, 128)]
    alpha = np.zeros_like(base_alpha)
    color_alpha = np.zeros_like(base_alpha)
    subject_core = np.zeros(base_alpha.shape, dtype=bool)
    warm_surface = np.zeros_like(subject_core)
    subject_seeds = np.zeros_like(subject_core)
    additive = np.zeros_like(subject_core)
    bright_rim = np.zeros_like(subject_core, dtype=np.uint8)
    glow_tinted = np.zeros_like(subject_core)
    pigment = np.zeros_like(subject_core)
    pale = np.zeros_like(subject_core)
    optically_weak = np.zeros_like(subject_core)
    plain_bg = np.zeros_like(subject_core)
    panel_color = np.zeros_like(subject_core)
    color_family = np.zeros_like(base_alpha)
    distinct_darkest_channel = np.zeros_like(subject_core)
    sparkle_core = np.zeros_like(subject_core)
    opaque = base_alpha >= 248
    headroom = np.maximum(255.0 - bg, 1.0)
    footroom = np.maximum(bg, 1.0)
    for rows in blocks:
        delta = rgb[rows].astype(np.float32) - bg
        highest, lowest = delta.max(axis=2), delta.min(axis=2)
        brightening = np.maximum(highest, 0.0)
        darkening = np.maximum(-lowest, 0.0)
        # A weak, evenly darkened patch is usually a backdrop shadow around
        # the glow. Dark props have stronger pigment or a change in hue.
        spread = highest - lowest
        material_signal = np.maximum(darkening, spread)
        light = brightening > darkening
        material = (darkening > signal_lo) & ((spread >= 1.5 * signal_lo) | (darkening >= 2 * signal_hi))
        light_confidence = np.clip((brightening - signal_lo) / max(1.0, signal_hi - signal_lo), 0.0, 1.0)
        # Detached weak material retains its least physical alpha. Supported
        # material reaches full alpha in the body repair below.
        material_confidence = np.clip((material_signal - signal_hi) / max(1.0, signal_hi), 0.0, 1.0)
        least_alpha = np.rint(255.0 * np.maximum(delta / headroom, -delta / footroom).max(axis=2))
        material_alpha = np.maximum(least_alpha, 255.0 * material_confidence)
        alpha[rows] = np.rint(np.where(light, least_alpha * light_confidence,
                                       np.where(material, material_alpha, 0))).astype(np.uint8)
        color_alpha[rows] = np.where(light, least_alpha, alpha[rows]).astype(np.uint8)
        pigment[rows] = ~light & material
        color_family[rows] = delta.argmin(axis=2)
        second_lowest = delta.sum(axis=2) - highest - lowest
        distinct_darkest_channel[rows] = second_lowest - lowest >= signal_lo / 2
        balanced = (lowest >= 2 * signal_lo) & (lowest >= .62 * highest - signal_lo / 2)
        warm = (delta[:, :, 0] >= highest - 1) & (lowest >= signal_lo) & (highest >= 2 * signal_hi)
        pale[rows] = light & (balanced | warm)
        warm_surface[rows] = warm
        additive[rows] = light & ~balanced & ~warm
        glow_tinted[rows] = light & (highest >= signal_hi) & (lowest >= -signal_lo) & (
            (delta[:, :, 2] >= highest - 1) & (highest - lowest >= 2 * signal_lo)
        )
        bright_rim[rows] = light & (brightening >= signal_hi)
        optically_weak[rows] = (highest < 1.25 * signal_hi) & (darkening <= signal_lo)
        plain_bg[rows] = (brightening <= signal_lo) & (darkening <= signal_lo)
        panel_color[rows] = (spread >= signal_lo) | (brightening >= signal_hi) | (darkening >= 2 * signal_hi)
        strong_pigment = (darkening >= 2 * signal_hi) | (spread >= signal_hi + signal_lo)
        subject_core[rows] = (base_alpha[rows] >= 180) & np.where(
            light, brightening >= signal_hi, strong_pigment
        )
        subject_seeds[rows] = subject_core[rows] & (opaque[rows] | ~light)
        sparkle_core[rows] = light & (brightening >= 2 * signal_hi)

    short_side = min(height, width)
    anchor = pigment & (base_alpha >= 180)
    count, labels = cv2.connectedComponents(pigment.astype(np.uint8), connectivity=8)
    supported = np.zeros(count, dtype=bool)
    supported[labels[anchor]] = True
    material_body = supported[labels]
    del labels
    radius = max(1, round(short_side * 0.003))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1,) * 2)
    local_radius = max(32, round(short_side * 0.085))
    distance = cv2.distanceTransform((~anchor).astype(np.uint8), cv2.DIST_L2, 5)
    pale_core = pale & (base_alpha >= 180) & (distance <= local_radius)
    away_from_pigment = distance >= short_side * 0.026
    del distance
    white = ((rgb.min(axis=2) >= 255 - signal_hi) & opaque).astype(np.uint8)
    white = cv2.morphologyEx(white, cv2.MORPH_OPEN, kernel).astype(bool)
    core = anchor | pale_core | white | (warm_surface & opaque)
    # When there is no shaded pigment, a broad opaque cloth surface is
    # sufficient support for its own folds. The narrow-rim check below still
    # handles local enclosed loops touching this material.
    independent_cloth = False
    if not np.any(anchor):
        cloth_radius = max(3, round(short_side * 0.014))
        cloth_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * cloth_radius + 1,) * 2)
        cloth = cv2.morphologyEx((pale & opaque).astype(np.uint8), cv2.MORPH_OPEN, cloth_kernel)
        core |= cloth.astype(bool)
        independent_cloth = np.count_nonzero(cloth) >= height * width * 0.005
    # Coherent nearby material supports short gaps in shaded folds.
    span = max(3, round(short_side * 0.075) | 1)
    opened = cv2.morphologyEx(core.astype(np.uint8), cv2.MORPH_OPEN, kernel)
    horizontal = cv2.morphologyEx(opened, cv2.MORPH_CLOSE, np.ones((1, span), np.uint8))
    vertical = cv2.morphologyEx(opened, cv2.MORPH_CLOSE, np.ones((span, 1), np.uint8))
    inside = (horizontal & vertical).astype(bool)
    body = core | (inside & opaque)
    bridge = np.ones((2 * max(radius, 3) + 1,) * 2, np.uint8)
    material_mask = material_body.astype(np.uint8)
    pigment_bridge = cv2.morphologyEx(material_mask, cv2.MORPH_CLOSE, bridge).astype(bool)
    # Fill a narrow panel between opposing material edges only where the
    # source has color or brightness distinct from neutral studio shadows.
    panel_span = max(35, round(short_side * 0.064) | 1)
    panel_kernel = np.ones((1, panel_span), np.uint8)
    bounded_panel = cv2.morphologyEx(material_mask, cv2.MORPH_CLOSE, panel_kernel).astype(bool)
    # A connected sheet of weak color can run from an opaque body into a
    # translucent ribbon. Nearby opaque pigment of the same hue corroborates
    # full-alpha repair. The darkest channel of the source delta is stable
    # through lightening or darkening of a pigmented fold.
    same_hue = _near_pigment_family(anchor & distinct_darkest_channel, color_family)
    del distinct_darkest_channel, color_family
    neural_material = material_body & (base_alpha >= 100)
    opaque_panel = neural_material | (same_hue & (material_body | (bounded_panel & panel_color)))
    crossing_light = pigment_bridge & (bright_rim > 0)
    repair = (base_alpha < 208) & (opaque_panel | (inside & pale) | crossing_light)
    del material_body, same_hue, pigment_bridge, bounded_panel, panel_color
    del opaque_panel, neural_material, crossing_light, material_mask
    edge = cv2.dilate(body.astype(np.uint8), kernel).astype(bool)
    subject = (body | (edge & ((base_alpha < 217) | ~optically_weak))) & (base_alpha > 0)
    count, labels = cv2.connectedComponents((subject_core | opaque).astype(np.uint8), connectivity=8)
    supported = np.zeros(count, dtype=bool)
    supported[labels[subject_seeds]] = True
    prior_body = supported[labels].astype(np.uint8)
    del labels, subject_core, subject_seeds
    prior = cv2.dilate(prior_body, kernel).astype(bool) & (base_alpha > 0)
    # Grey leaks have high neural coverage over a broad, unshaded field.
    suspect = prior & (base_alpha >= 217) & away_from_pigment
    del prior_body, away_from_pigment
    suspect &= (additive | optically_weak) & ~inside
    leak_width = max(2, round(short_side * 0.013))
    leak_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * leak_width + 1,) * 2)
    suspect = cv2.morphologyEx(suspect.astype(np.uint8),cv2.MORPH_OPEN,leak_kernel)
    _, _, leak_stats, _ = cv2.connectedComponentsWithStats(suspect, connectivity=8)
    largest_leak = max(leak_stats[1:, cv2.CC_STAT_AREA], default=0)
    feather = None
    if not independent_cloth and largest_leak >= height * width * 0.0035:
        leak_dist = cv2.distanceTransform(1 - suspect, cv2.DIST_L2, 5)
        solid_width = max(3, round(short_side * 0.018))
        solid_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * solid_width + 1,) * 2)
        broad_material = cv2.morphologyEx(anchor.astype(np.uint8), cv2.MORPH_OPEN, solid_kernel)
        material_dist = cv2.distanceTransform(1 - broad_material, cv2.DIST_L2, 5)
        # Bright cloth remains eligible close to actual matter. The glow
        # color needs closer corroboration than pale cloth or warm skin.
        far_from_material = (material_dist > short_side * 0.060) | (
            glow_tinted & (material_dist > short_side * 0.030)
        )
        removed = far_from_material & ~pigment & ~inside & (base_alpha >= 180)
        subject &= ~removed
        del material_dist, far_from_material, removed
        if radius > 1:
            # Smooth only the transition between the two matte estimates.
            # Mixed pixels near uncertain cloth edges must not jump from
            # fully opaque to a light-only estimate from pixel to pixel.
            feather_width = max(2.0, short_side * 0.018)
            np.subtract(short_side * 0.28, leak_dist, out=leak_dist)
            leak_dist /= feather_width
            clean_weight = np.clip(leak_dist, 0, 1, out=leak_dist)
            feather = cv2.GaussianBlur(subject.astype(np.float32), (0, 0), 1.8 * radius)
            feather = np.rint(255 * (clean_weight * feather + (1 - clean_weight) * prior)).astype(np.uint8)
            feather[pigment | optically_weak] = np.where(
                feather[pigment | optically_weak] >= 128, 255, 0
            )
            del clean_weight
        else:
            subject |= prior & (leak_dist >= short_side * 0.23)
        del leak_dist
    else:
        optical_loops = _closed_optical_loops(
            bright_rim, plain_bg & (base_alpha < 128), optically_weak & (base_alpha >= 217)
        )
        subject = (subject | prior) & ~(optical_loops & ~pigment)
    subject &= ~repair
    if luminous_glow_clean:
        matte = clean_luminous_bg_haze(
            rgb_img, matte, bg_rgb=bg, corner_zero_px=corner_zero_px,
            opaque_glow_regions=opaque_glow_regions, preserve_edges=subject,
        )
        # Authored regions can identify opaque neural artifacts as optical FX.
        unchanged_alpha = np.asarray(matte)[:, :, 3] == base_alpha
        subject &= unchanged_alpha
        if feather is not None:
            feather[~unchanged_alpha] = 0
    if feather is not None:
        feather[repair | (base_alpha == 0)] = 0
        subject = feather == 255
    alpha[subject] = 0
    alpha[repair] = color_alpha[repair] = 255

    area_scale = (height / 1440.0) ** 2
    min_area = max(10, round(min_fx_area_at_1440 * area_scale))
    _, labels, stats, _ = cv2.connectedComponentsWithStats((alpha > 0).astype(np.uint8), connectivity=8)
    keep = stats[:, cv2.CC_STAT_AREA] >= min_area
    # Keep compact sparkles with several strong pixels. A single hot pixel or
    # a small patch of weak plate noise still falls below the component gates.
    min_sparkle_area = max(2, round(5 * area_scale))
    strong_pixel_count = np.bincount(labels[sparkle_core], minlength=len(stats))
    keep |= strong_pixel_count >= min_sparkle_area
    keep[0] = False
    selected = keep[labels]
    del labels

    out = np.array(matte)
    if feather is None:
        out[~(subject | selected)] = 0
    else:
        out[~((feather > 0) | selected)] = 0
    for rows in blocks:
        mask = selected[rows]
        if feather is not None:
            support = feather[rows]
            mask = mask | ((support > 0) & (support < 255))
        if not np.any(mask):
            continue

        pixels = out[rows]
        delta = rgb[rows][mask].astype(np.float32) - bg
        straight = np.clip(bg + delta * (255.0 / np.maximum(color_alpha[rows][mask, None], 1)), 0, 255)
        optical_alpha = np.where(selected[rows][mask], alpha[rows][mask], 0)
        if feather is not None:
            # Interpolate premultiplied colors, then store straight RGBA.
            weights = support[mask].astype(np.float32) / 255.0
            neural_alpha = pixels[mask, 3] * weights
            optical_alpha = optical_alpha * (1 - weights)
            merged_alpha = neural_alpha + optical_alpha
            rgb_sum = pixels[mask, :3] * neural_alpha[:, None] + straight * optical_alpha[:, None]
            straight = rgb_sum / np.maximum(merged_alpha[:, None], 1)
            optical_alpha = merged_alpha
        pixels[mask, :3] = np.rint(straight).astype(np.uint8)
        pixels[mask, 3] = np.rint(optical_alpha).astype(np.uint8)

    c = max(1, corner_zero_px)
    out[:c, :c] = out[:c, -c:] = out[-c:, :c] = out[-c:, -c:] = 0
    return Image.fromarray(out)


def _region_axis_falloff(
    start: float, end: float, length: int, feather_px: float,
) -> tuple[slice, np.ndarray]:
    start_px, end_px = start * length, end * length
    indices = slice(int(np.floor(start_px)), int(np.ceil(end_px)))
    centers = np.arange(indices.start, indices.stop, dtype=np.float32) + 0.5
    weights = np.ones_like(centers)
    # At a physical canvas edge there is no visible border to feather.
    if start > 0:
        weights = np.minimum(weights, (centers - start_px) / feather_px)
    if end < 1:
        weights = np.minimum(weights, (end_px - centers) / feather_px)
    weights = np.clip(weights, 0.0, 1.0)
    return indices, weights * weights * (3.0 - 2.0 * weights)


def clean_luminous_bg_haze(
    rgb_img: Image.Image,
    matted_rgba: Image.Image,
    *,
    bg_rgb: np.ndarray | None = None,
    lo_tol: float = 12.0,
    hi_tol: float = 34.0,
    alpha_cap: float = 248.0,
    corner_zero_px: int = 4,
    opaque_glow_regions: tuple[NormalizedRegion, ...] = (),
    preserve_edges: np.ndarray | None = None,
) -> Image.Image:
    """Remove backdrop haze around translucent VFX and optional opaque mask artifacts."""
    rgb = np.asarray(rgb_img if rgb_img.mode == "RGB" else rgb_img.convert("RGB"))
    rgba = np.array(matted_rgba if matted_rgba.mode == "RGBA" else matted_rgba.convert("RGBA"))
    bg = bg_rgb if bg_rgb is not None else sample_corner_bg(rgb)

    height, width = rgba.shape[:2]
    regions = []
    for left, top, right, bottom in opaque_glow_regions:
        feather_px = min(
            max(1.0, min(width, height) * 0.006),
            (right - left) * width / 2,
            (bottom - top) * height / 2,
        )
        xs, x_weights = _region_axis_falloff(left, right, width, feather_px)
        ys, y_weights = _region_axis_falloff(top, bottom, height, feather_px)
        regions.append((xs, ys, x_weights, y_weights))

    has_cleanup = bool(regions)
    for start in range(0, height, 128):
        stop = min(start + 128, height)
        rows = rgba[start:stop]
        alpha = rows[:, :, 3].astype(np.float32)
        delta = rgb[start:stop].astype(np.float32) - bg
        dist = np.linalg.norm(delta, axis=-1)
        haze = (alpha > 0.0) & (alpha < alpha_cap) & (dist < hi_tol)
        if preserve_edges is not None:
            haze &= ~preserve_edges[start:stop]
        if not regions and not np.any(haze):
            continue
        factor = np.clip((dist - lo_tol) / max(1.0, hi_tol - lo_tol), 0.0, 1.0)
        opacity = np.where(haze, factor, 1.0)
        for xs, ys, x_weights, y_weights in regions:
            top, bottom = max(start, ys.start), min(stop, ys.stop)
            if top >= bottom:
                continue
            strength = y_weights[top - ys.start:bottom - ys.start, None] * x_weights[None, :]
            region = np.s_[top - start:bottom - start, xs]
            opaque = (alpha[region] >= alpha_cap) & (dist[region] < hi_tol)
            attenuated = 1.0 - strength * (1.0 - factor[region])
            # Overlapping regions take the strongest cleanup once.
            region_opacity = opacity[region]
            np.minimum(region_opacity, attenuated, out=region_opacity, where=opaque)
        has_cleanup = True
        alpha *= opacity
        remaining = (opacity < 1.0) & (alpha >= 10.0)
        if np.any(remaining):
            a_norm = alpha[remaining, None] / 255.0
            color = (delta[remaining] + a_norm * bg) / np.maximum(a_norm, 0.16)
            rows[remaining, :3] = np.clip(np.rint(color), 0, 255).astype(np.uint8)
        rows[:, :, 3] = np.where(alpha < 10.0, 0, np.rint(alpha)).astype(np.uint8)

    if has_cleanup:
        rgba[rgba[:, :, 3] < 10] = 0
    c = max(1, corner_zero_px)
    rgba[:c, :c] = rgba[:c, -c:] = rgba[-c:, :c] = rgba[-c:, -c:] = 0
    return Image.fromarray(rgba)


def recover_luminous_trails_from_plate(
    frame: Image.Image, matte: Image.Image, *, corner_zero_px: int,
    glow_only_regions: tuple[NormalizedRegion, ...] = (),
) -> Image.Image:
    """Recover isolated light on a uniform studio plate, retaining the subject's dense material."""
    rgb = np.asarray(frame.convert("RGB"), dtype=np.float32)
    bg = sample_corner_bg(rgb)
    delta = rgb - bg
    brightening = np.maximum(delta.max(axis=2), 0)
    darkening = np.maximum(-delta.min(axis=2), 0)
    original = np.asarray(matte.getchannel("A"), dtype=np.float32) / 255

    # Protect skin, dark linework and pigmented silk. Require local thickness so
    # a narrow gold highlight cannot turn an isolated light trail into opaque paint.
    red, green, blue = rgb.transpose(2, 0, 1)
    pigment = (darkening > 15) | ((red - green > 15) & (red - blue > 32))
    violet = blue - green
    pigment |= (violet > 14) & (green < bg[1] + 15)
    width = min(original.shape)
    radius = max(1, round(width * 0.002))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1,) * 2)
    dense = cv2.morphologyEx(((original > 0.55) & pigment).astype(np.uint8), cv2.MORPH_CLOSE, kernel)
    interior = cv2.distanceTransform(dense, cv2.DIST_L2, 5) > width * 0.004
    distance = cv2.distanceTransform((~interior).astype(np.uint8), cv2.DIST_L2, 5)
    support = np.clip(1.65 - distance / max(1.0, width * 0.016), 0, 1)
    support = support * support * (3 - 2 * support)
    silk = np.clip((violet - 5) / 18, 0, 1) * np.clip((bg[1] + 20 - green) / 20, 0, 1)
    support = np.maximum(support, 0.72 * silk)
    for left, top, right, bottom in glow_only_regions:
        # In a source-verified opening only the trail contributes light.
        feather = max(1.0, width * 0.006)
        xs, wx = _region_axis_falloff(left, right, frame.width, feather)
        ys, wy = _region_axis_falloff(top, bottom, frame.height, feather)
        support[ys, xs] *= 1 - wy[:, None] * wx[None, :]

    # The least alpha that can explain each source channel on this plate keeps
    # the golden and violet trails luminous on black and clear on white.
    alpha = np.maximum(delta / np.maximum(255 - bg, 1), -delta / np.maximum(bg, 1)).max(axis=2)
    signal = np.maximum(brightening, darkening)
    alpha *= np.clip((signal - 4) / 7, 0, 1)
    alpha[(brightening < darkening) & (original < 0.04)] = 0
    alpha += support * np.maximum(original - alpha, 0)
    c = max(1, corner_zero_px)
    alpha[:c, :c] = alpha[:c, -c:] = alpha[-c:, :c] = alpha[-c:, -c:] = 0
    color = np.clip(bg + delta / np.maximum(alpha[:, :, None], 1 / 255), 0, 255)
    out = np.rint(np.dstack((color, alpha * 255))).astype(np.uint8)
    out[out[:, :, 3] == 0] = 0
    return Image.fromarray(out)


def recover_exterior_light_cached(
    raw: list[Image.Image], mattes: list[Path], subject_mask: Path, *, cache_dir: Path,
    corner_zero_px: int, effect_only_frames: set[int], force: bool = False,
) -> list[Path]:
    """Separate studio light from the slate outside a registered character mask."""
    mask_digest = hashlib.sha256(subject_mask.read_bytes()).hexdigest()
    with Image.open(subject_mask) as encoded:
        if encoded.mode != "L" or encoded.width * raw[0].height != encoded.height * raw[0].width:
            raise ValueError("glow_subject_mask must be a grayscale image with the source aspect ratio")
        reference = encoded.copy()
    result = []
    for index, (frame, base) in enumerate(zip(raw, mattes, strict=True)):
        if index in effect_only_frames:
            result.append(base)
            continue
        with base.open("rb") as stream:
            base_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        plate_digest = hashlib.sha256(frame.tobytes()).hexdigest()
        key = hashlib.sha256(
            f"body-island/{plate_digest}/{base_digest}/{mask_digest}/{corner_zero_px}".encode()
        ).hexdigest()[:20]
        dest = cache_dir / "optical" / base.parent.name / f"{index:03d}_{key}.png"
        if force or not dest.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            with Image.open(base) as pigment:
                # Starlight can fall inside the reference hair or skirt silhouette.
                # Keep the connected subject and its fringe in this particular pose.
                a = np.asarray(pigment.getchannel("A").resize(reference.size, Image.Resampling.BILINEAR))
                count, labels, stats, _ = cv2.connectedComponentsWithStats((a >= 24).astype(np.uint8))
                if count < 2:
                    raise ValueError("protected glow frame has no visible subject")
                subject = (labels == 1 + stats[1:, cv2.CC_STAT_AREA].argmax()).astype(np.uint8) * 255
                radius = max(1, round(reference.width * .003))
                kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
                fringe = cv2.GaussianBlur(cv2.dilate(subject, kernel), (0, 0), max(.5, radius / 2))
                protect = Image.fromarray(np.minimum(np.asarray(reference), fringe)).resize(frame.size, Image.Resampling.BILINEAR)
                optical = recover_luminous_trails_from_plate(
                    frame, pigment, corner_zero_px=corner_zero_px,
                    glow_only_regions=((0.0, 0.0, 1.0, 1.0),),
                )
                blended = Image.composite(pigment, optical, protect)
                temp = dest.with_name(f"{dest.stem}_{uuid.uuid4().hex}.tmp")
                try:
                    blended.save(temp, format="PNG", compress_level=1)
                    temp.replace(dest)
                finally:
                    temp.unlink(missing_ok=True)
        result.append(dest)
    return result


def matte_frames_cached(
    frames: list[Image.Image],
    config: MattingConfig,
    cache_dir: Path,
    cache_tag: str,
    *,
    force: bool = False,
    rescue_detached_fx: bool = False,
    rescue_optical_fx: bool = False,
    luminous_glow_clean: bool = False,
    opaque_glow_regions: tuple[NormalizedRegion, ...] = (),
    recover_luminous_trails: bool = False,
    glow_only_regions: dict[int, tuple[NormalizedRegion, ...]] | None = None,
    overlay_alpha_mode: str | None = None,
) -> list[Image.Image]:
    paths = matte_frame_paths_cached(
        frames, config, cache_dir, cache_tag, force=force,
        rescue_detached_fx=rescue_detached_fx, rescue_optical_fx=rescue_optical_fx,
        luminous_glow_clean=luminous_glow_clean,
        opaque_glow_regions=opaque_glow_regions,
        recover_luminous_trails=recover_luminous_trails,
        glow_only_regions=glow_only_regions,
        overlay_alpha_mode=overlay_alpha_mode,
    )
    images = []
    for path in paths:
        with Image.open(path) as frame:
            images.append(frame.convert("RGBA"))
    return images


def matte_frame_paths_cached(
    frames: list[Image.Image],
    config: MattingConfig,
    cache_dir: Path,
    cache_tag: str,
    *,
    force: bool = False,
    rescue_detached_fx: bool = False,
    rescue_optical_fx: bool = False,
    luminous_glow_clean: bool = False,
    opaque_glow_regions: tuple[NormalizedRegion, ...] = (),
    recover_luminous_trails: bool = False,
    glow_only_regions: dict[int, tuple[NormalizedRegion, ...]] | None = None,
    overlay_alpha_mode: str | None = None,
) -> list[Path]:
    """Populate the matte cache and return paths so the build can stream frames."""
    if overlay_alpha_mode not in (None, "additive_black", "cosmic_domain"):
        raise ValueError("overlay_alpha_mode must be additive_black or cosmic_domain")
    use_birefnet = config.model_name == _BIREFNET_MODEL
    sample_digest = hashlib.sha256()
    if use_birefnet or rescue_optical_fx:
        # A thumbnail signature can miss a changed body edge, trail or prop.
        for frame in frames:
            sample_digest.update(frame.tobytes())
    elif frames:
        for idx in sorted({0, len(frames) // 2, len(frames) - 1}):
            sample_digest.update(frames[idx].resize((32, 32)).tobytes())
    cfg_dict = {
        "tag": cache_tag,
        "count": len(frames),
        "size": frames[0].size if frames else [0, 0],
        "content_sig": sample_digest.hexdigest()[:16],
        "model": config.model_name,
        "alpha_floor": config.alpha_floor,
        "bg_color_tol": config.bg_color_tol,
        "despill": config.despill_strength,
    }
    if use_birefnet:
        cfg_dict.update(birefnet_v=1, corner_zero_px=config.corner_zero_px)
    if rescue_detached_fx:
        cfg_dict["rescue_detached_fx"] = True
    if rescue_optical_fx:
        cfg_dict.update(
            rescue_optical_fx=4,
            corner_zero_px=config.corner_zero_px,
            bg_semi_alpha_cap=config.bg_semi_alpha_cap,
            min_component_area_ratio=config.min_component_area_ratio,
        )
    if luminous_glow_clean:
        cfg_dict["luminous_glow_clean"] = True
    if opaque_glow_regions:
        cfg_dict["opaque_glow_regions"] = opaque_glow_regions
    if recover_luminous_trails:
        cfg_dict["recover_luminous_trails"] = True
    if glow_only_regions:
        cfg_dict["glow_only_regions"] = glow_only_regions
    if overlay_alpha_mode is not None:
        cfg_dict["overlay_alpha_mode"] = overlay_alpha_mode
    cfg_key = hashlib.sha256(
        json.dumps(cfg_dict, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    out_dir = cache_dir / "matted" / f"{cache_tag}_{cfg_key}"
    done_marker = out_dir / "_done.json"
    paths = [out_dir / f"matted_{i:03d}.png" for i in range(len(frames))]

    if not force and done_marker.is_file() and all(p.is_file() for p in paths):
        return paths

    out_dir.mkdir(parents=True, exist_ok=True)
    done_marker.unlink(missing_ok=True)
    if overlay_alpha_mode == "additive_black":
        for frame, path in zip(frames, paths, strict=True):
            extract_additive_black(frame).save(path, compress_level=1)
        done_marker.write_text(
            json.dumps({"count": len(paths), "overlay_alpha_mode": overlay_alpha_mode}, indent=2),
            encoding="utf-8",
        )
        return paths

    if overlay_alpha_mode == "cosmic_domain":
        # Pick the studio-gray reference from whichever endpoint frame has a uniform studio border
        first_rgb = np.asarray(frames[0].convert("RGB"), dtype=np.float32)
        last_rgb = np.asarray(frames[-1].convert("RGB"), dtype=np.float32)
        default_gray = np.array([142.0, 142.0, 152.0], dtype=np.float32)
        _, std0 = _border_stats(first_rgb, default_gray)
        _, std1 = _border_stats(last_rgb, default_gray)
        if min(std0, std1) < 12.0:
            studio_gray = sample_corner_bg(first_rgb if std0 <= std1 else last_rgb).astype(np.float32)
        else:
            studio_gray = default_gray
        h0, w0 = first_rgb.shape[:2]
        vignette = _cosmic_domain_vignette(h0, w0)
        for frame, path in zip(frames, paths, strict=True):
            extract_cosmic_domain(
                frame, studio_gray=studio_gray, config=config, vignette=vignette
            ).save(path, compress_level=1)
        done_marker.write_text(
            json.dumps(
                {"count": len(paths), "overlay_alpha_mode": overlay_alpha_mode, "studio_gray": studio_gray.tolist()},
                indent=2,
            ),
            encoding="utf-8",
        )
        return paths

    bg_rgb = sample_corner_bg(np.asarray(frames[0].convert("RGB")))
    for index, (frame, path) in enumerate(zip(frames, paths, strict=True)):
        if index and (use_birefnet or rescue_optical_fx):
            rgb = frame if frame.mode == "RGB" else frame.convert("RGB")
            bg_rgb = sample_corner_bg(np.asarray(rgb))
        if use_birefnet:
            matted = compose_birefnet_matte(
                frame, _predict_birefnet_alpha(frame), bg_rgb=bg_rgb,
                rescue_optical_fx=(rescue_optical_fx or rescue_detached_fx),
                corner_zero_px=config.corner_zero_px,
            )
        else:
            matted = matte_frame(frame, config, bg_rgb=bg_rgb)
            if rescue_optical_fx:
                matted = apply_optical_fx_rescue(
                    frame, matted, bg_rgb=bg_rgb, corner_zero_px=config.corner_zero_px,
                    luminous_glow_clean=luminous_glow_clean, opaque_glow_regions=opaque_glow_regions,
                )
            else:
                if luminous_glow_clean:
                    matted = clean_luminous_bg_haze(
                        frame, matted, bg_rgb=bg_rgb, corner_zero_px=config.corner_zero_px,
                        opaque_glow_regions=opaque_glow_regions,
                    )
                if rescue_detached_fx:
                    matted = apply_detached_fx_rescue(
                        frame, matted, bg_rgb=bg_rgb, corner_zero_px=config.corner_zero_px
                    )
        # Body-free comet and flash frames can use optical alpha after detached-FX
        # rescue. The unmarked character frames keep their original pigment matte.
        frame_regions = glow_only_regions.get(index, ()) if glow_only_regions else ()
        region_recovery = use_birefnet or (rescue_detached_fx and luminous_glow_clean)
        if recover_luminous_trails or (frame_regions and region_recovery):
            matted = recover_luminous_trails_from_plate(
                frame, matted, corner_zero_px=config.corner_zero_px,
                glow_only_regions=frame_regions,
            )
        matted.save(path, compress_level=1)

    done_marker.write_text(
        json.dumps({"count": len(paths), "bg_rgb": bg_rgb.tolist()}, indent=2),
        encoding="utf-8",
    )
    return paths
