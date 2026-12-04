"""Hybrid rembg (isnet-anime) + uniform-background despill matting."""

from __future__ import annotations

import hashlib
import uuid
import json
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

from .spec import MattingConfig, NormalizedRegion

_SESSIONS: dict[str, Any] = {}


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


def extract_additive_black(frame: Image.Image) -> Image.Image:
    """Recover straight alpha while preserving every color channel over black."""
    rgb = np.asarray(frame.convert("RGB"), dtype=np.float32)
    alpha = rgb.max(axis=2)
    peak = alpha[:, :, None]
    straight = np.divide(rgb * 255, peak, out=np.zeros_like(rgb), where=peak > 0)
    return Image.fromarray(np.rint(np.dstack((straight, alpha))).astype(np.uint8))


def matte_frame(
    frame: Image.Image,
    config: MattingConfig,
    *,
    bg_rgb: np.ndarray | None = None,
) -> Image.Image:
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
) -> Image.Image:
    """Remove backdrop haze around translucent VFX and optional opaque mask artifacts."""
    rgb = np.asarray(rgb_img.convert("RGB"), dtype=np.float32)
    rgba = np.asarray(matted_rgba.convert("RGBA"), dtype=np.float32)
    bg = bg_rgb if bg_rgb is not None else sample_corner_bg(rgb)

    alpha = rgba[:, :, 3].copy()
    out_rgb = rgba[:, :, :3].copy()
    dist = np.linalg.norm(rgb - bg[None, None, :], axis=-1)

    haze = (alpha > 0.0) & (alpha < alpha_cap) & (dist < hi_tol)
    if opaque_glow_regions or np.any(haze):
        factor = np.clip((dist - lo_tol) / max(1.0, hi_tol - lo_tol), 0.0, 1.0)
        if opaque_glow_regions:
            opacity = np.where(haze, factor, 1.0)
            height, width = alpha.shape
            for left, top, right, bottom in opaque_glow_regions:
                feather_px = min(
                    max(1.0, min(width, height) * 0.006),
                    (right - left) * width / 2,
                    (bottom - top) * height / 2,
                )
                xs, x_weights = _region_axis_falloff(left, right, width, feather_px)
                ys, y_weights = _region_axis_falloff(top, bottom, height, feather_px)
                strength = y_weights[:, None] * x_weights[None, :]
                region = np.s_[ys, xs]
                opaque = (alpha[region] >= alpha_cap) & (dist[region] < hi_tol)
                attenuated = 1.0 - strength * (1.0 - factor[region])
                # Overlapping regions combine by taking the strongest cleanup once.
                region_opacity = opacity[region]
                np.minimum(region_opacity, attenuated, out=region_opacity, where=opaque)
            haze = opacity < 1.0
            factor = opacity
        alpha = np.where(haze, alpha * factor, alpha)
        alpha[alpha < 10.0] = 0.0
        # Un-premultiply backdrop out of remaining translucent glow
        rem = haze & (alpha >= 10.0)
        if np.any(rem):
            a_norm = np.clip(alpha[rem, None] / 255.0, 0.0, 1.0)
            a_safe = np.maximum(a_norm, 0.16)
            out_rgb[rem] = np.clip((rgb[rem] - (1.0 - a_norm) * bg[None, :]) / a_safe, 0.0, 255.0)
        out_rgb[alpha == 0.0] = 0.0

    c = max(1, corner_zero_px)
    alpha[:c, :c] = 0.0
    alpha[:c, -c:] = 0.0
    alpha[-c:, :c] = 0.0
    alpha[-c:, -c:] = 0.0

    merged = np.dstack(
        [
            np.clip(np.rint(out_rgb), 0, 255).astype(np.uint8),
            np.clip(np.rint(alpha), 0, 255).astype(np.uint8),
        ]
    )
    return Image.fromarray(merged, mode="RGBA")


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
    luminous_glow_clean: bool = False,
    opaque_glow_regions: tuple[NormalizedRegion, ...] = (),
    recover_luminous_trails: bool = False,
    glow_only_regions: dict[int, tuple[NormalizedRegion, ...]] | None = None,
    overlay_alpha_mode: str | None = None,
) -> list[Image.Image]:
    paths = matte_frame_paths_cached(
        frames, config, cache_dir, cache_tag, force=force,
        rescue_detached_fx=rescue_detached_fx, luminous_glow_clean=luminous_glow_clean,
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
    luminous_glow_clean: bool = False,
    opaque_glow_regions: tuple[NormalizedRegion, ...] = (),
    recover_luminous_trails: bool = False,
    glow_only_regions: dict[int, tuple[NormalizedRegion, ...]] | None = None,
    overlay_alpha_mode: str | None = None,
) -> list[Path]:
    """Populate the matte cache and return paths so the build can stream frames."""
    if overlay_alpha_mode not in (None, "additive_black"):
        raise ValueError("overlay_alpha_mode must be additive_black")
    sample_digest = hashlib.sha256()
    if frames:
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
    if rescue_detached_fx:
        cfg_dict["rescue_detached_fx"] = True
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

    bg_rgb = sample_corner_bg(np.asarray(frames[0].convert("RGB"), dtype=np.float32))
    for index, (frame, path) in enumerate(zip(frames, paths, strict=True)):
        matted = matte_frame(frame, config, bg_rgb=bg_rgb)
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
        if recover_luminous_trails or (rescue_detached_fx and luminous_glow_clean and frame_regions):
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
