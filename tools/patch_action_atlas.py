"""Modular single-action atlas patcher for DesktopCompanion pet packs.

Allows cropping, color/exposure/sharpness grading, re-sharding, or frame-replacing
a SINGLE action inside an existing pet pack without re-encoding or touching any
other action's spritesheets. If the target action currently shares an atlas with
other actions, it is cleanly promoted to its own dedicated modular `rowStrips`
atlas so future edits to that action remain 100% isolated.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import sys
import tempfile
from typing import Iterable

import numpy as np
from PIL import Image, ImageFilter

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from shiyi_desktop_pet.pet_registry import PetRegistry


def _atlas_columns(pack_dir: Path, atlas: dict) -> int:
    if "columns" in atlas and atlas["columns"]:
        return int(atlas["columns"])
    strips = atlas.get("rowStrips") or []
    first = pack_dir / (strips[0] if strips else atlas["path"])
    with Image.open(first) as im:
        return max(1, im.width // int(atlas["cellWidth"]))


def _load_action_frames(pack_dir: Path, doc: dict, action_id: str) -> list[Image.Image]:
    act = doc["actions"][action_id]
    layer = act["layers"][0]
    atlas = doc["atlases"][layer["atlas"]]
    cw, ch = int(atlas["cellWidth"]), int(atlas["cellHeight"])
    cols = _atlas_columns(pack_dir, atlas)
    n = int(act["frameCount"])
    row0 = int(layer["row"])
    col0 = int(layer.get("startColumn", 0))
    strips = atlas.get("rowStrips") or []

    frames: list[Image.Image] = []
    if strips:
        strip_cache: dict[int, Image.Image] = {}
        try:
            for idx in range(n):
                r, c = divmod(row0 * cols + col0 + idx, cols)
                if r not in strip_cache:
                    # Keep cache small (only current row needed for sequential reads)
                    for old_r in list(strip_cache):
                        if old_r != r:
                            strip_cache.pop(old_r).close()
                    strip_cache[r] = Image.open(pack_dir / strips[r]).convert("RGBA")
                si = strip_cache[r]
                frames.append(si.crop((c * cw, 0, (c + 1) * cw, ch)))
        finally:
            for img in strip_cache.values():
                img.close()
    else:
        with Image.open(pack_dir / atlas["path"]) as sh:
            rgba = sh.convert("RGBA")
            for idx in range(n):
                r, c = divmod(row0 * cols + col0 + idx, cols)
                frames.append(rgba.crop((c * cw, r * ch, (c + 1) * cw, (r + 1) * ch)))
    return frames


def _compute_tight_crop(
    frames: Iterable[Image.Image],
    *,
    cell_w: int,
    cell_h: int,
    alpha_threshold: int = 8,
    pad: int = 24,
    align: int = 16,
) -> tuple[int, int, int, int]:
    """Return (x0, y0, new_w, new_h) tight bounding box across all frames."""
    min_x, min_y, max_x, max_y = cell_w, cell_h, -1, -1
    for im in frames:
        alpha = np.asarray(im, dtype=np.uint8)[:, :, 3]
        ys, xs = np.where(alpha > alpha_threshold)
        if len(ys):
            x_lo, x_hi = int(xs.min()), int(xs.max())
            y_lo, y_hi = int(ys.min()), int(ys.max())
            if x_lo < min_x:
                min_x = x_lo
            if x_hi > max_x:
                max_x = x_hi
            if y_lo < min_y:
                min_y = y_lo
            if y_hi > max_y:
                max_y = y_hi
    if max_x < min_x or max_y < min_y:
        return 0, 0, cell_w, cell_h
    x0 = max(0, min_x - pad)
    y0 = max(0, min_y - pad)
    x1 = min(cell_w, max_x + 1 + pad)
    y1 = min(cell_h, max_y + 1 + pad)
    new_w = min(cell_w, max(align, ((x1 - x0 + align - 1) // align) * align))
    new_h = min(cell_h, max(align, ((y1 - y0 + align - 1) // align) * align))
    if x0 + new_w > cell_w:
        x0 = max(0, cell_w - new_w)
    if y0 + new_h > cell_h:
        y0 = max(0, cell_h - new_h)
    return x0, y0, new_w, new_h


def _grade_frame(
    im: Image.Image,
    *,
    exposure_ev: float = 0.0,
    gamma: float = 1.0,
    highlight_compress: float = 0.0,
    contrast: float = 1.0,
    unsharp_radius: float = 0.0,
    unsharp_percent: int = 0,
    unsharp_threshold: int = 3,
) -> Image.Image:
    """Apply subtle exposure/gamma/highlight/sharpen adjustments on RGB while keeping alpha untouched."""
    need_tone = (
        abs(exposure_ev) > 1e-4
        or abs(gamma - 1.0) > 1e-4
        or abs(highlight_compress) > 1e-4
        or abs(contrast - 1.0) > 1e-4
    )
    out = im
    if need_tone:
        arr = np.asarray(out, dtype=np.float32)
        rgb = arr[:, :, :3] / 255.0
        alpha = arr[:, :, 3:4]
        if abs(exposure_ev) > 1e-4:
            rgb = rgb * (2.0 ** float(exposure_ev))
        if abs(highlight_compress) > 1e-4:
            # Smooth highlight shoulder rolloff above 0.72 to recover washed-out brights
            knee = 0.72
            strength = max(0.0, min(1.0, float(highlight_compress)))
            above = np.maximum(0.0, rgb - knee)
            rolled = knee + (above / (1.0 + above * (2.5 * strength)))
            rgb = np.where(rgb > knee, rolled, rgb)
        rgb = np.clip(rgb, 0.0, 1.0)
        if abs(gamma - 1.0) > 1e-4:
            rgb = np.power(rgb, float(gamma))
        if abs(contrast - 1.0) > 1e-4:
            rgb = (rgb - 0.5) * float(contrast) + 0.5
        rgb = np.clip(rgb * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
        merged = np.concatenate([rgb, alpha.astype(np.uint8)], axis=2)
        out = Image.fromarray(merged, mode="RGBA")

    if unsharp_radius > 0 and unsharp_percent > 0:
        r, g, b, a = out.split()
        rgb_img = Image.merge("RGB", (r, g, b)).filter(
            ImageFilter.UnsharpMask(
                radius=float(unsharp_radius),
                percent=int(unsharp_percent),
                threshold=int(unsharp_threshold),
            )
        )
        r2, g2, b2 = rgb_img.split()
        out = Image.merge("RGBA", (r2, g2, b2, a))
    return out


def _actions_using_atlas(doc: dict, atlas_key: str) -> list[str]:
    users = []
    for ak, av in doc.get("actions", {}).items():
        if any(layer.get("atlas") == atlas_key for layer in av.get("layers", [])):
            users.append(ak)
    return users


def _unique_modular_atlas_key(doc: dict, action_id: str) -> str:
    clean = "".join(ch for ch in action_id if ch.isalnum())
    base = ("act" + (clean[:1].upper() + clean[1:] if clean else "Custom"))[:58]
    atlases = doc.get("atlases", {})
    if base not in atlases:
        return base
    idx = 2
    while f"{base}{idx}" in atlases:
        idx += 1
    return f"{base}{idx}"


def patch_single_action(
    pack_dir: Path,
    action_id: str,
    *,
    from_frames_dir: Path | None = None,
    crop_tight: bool = False,
    pad: int = 24,
    cols: int | None = None,
    exposure_ev: float = 0.0,
    gamma: float = 1.0,
    highlight_compress: float = 0.0,
    contrast: float = 1.0,
    unsharp_radius: float = 0.0,
    unsharp_percent: int = 0,
    unsharp_threshold: int = 3,
    webp_quality: int = 90,
    webp_method: int = 4,
    lossless: bool = False,
    workers: int = 4,
    mirror_partner: str | None = None,
) -> dict:
    """Surgically patch one action (and optional mirrored Left/Right partner) in-place."""
    pack_dir = Path(pack_dir)
    manifest_path = pack_dir / "pet.json"
    doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    if action_id not in doc["actions"]:
        raise KeyError(f"Action {action_id!r} not found in {manifest_path}")

    act = doc["actions"][action_id]
    if len(act.get("layers", [])) != 1:
        raise ValueError(f"Action {action_id!r} must have exactly 1 layer for modular patching")
    layer = act["layers"][0]
    old_atlas_key = layer["atlas"]
    old_atlas = doc["atlases"][old_atlas_key]

    # Identify partner actions (e.g. burstLeft sharing exact same cells as burstRight)
    partner_ids: list[str] = []
    if mirror_partner and mirror_partner in doc["actions"]:
        partner_ids.append(mirror_partner)
    else:
        for other_id, other_act in doc["actions"].items():
            if other_id == action_id:
                continue
            olayers = other_act.get("layers", [])
            if (
                len(olayers) == 1
                and olayers[0].get("atlas") == old_atlas_key
                and olayers[0].get("row") == layer["row"]
                and olayers[0].get("startColumn", 0) == layer.get("startColumn", 0)
                and other_act.get("frameCount") == act.get("frameCount")
            ):
                partner_ids.append(other_id)

    # Load frames
    if from_frames_dir is not None:
        files = sorted(
            p for p in Path(from_frames_dir).iterdir()
            if p.suffix.lower() in {".png", ".webp"}
        )
        if not files:
            raise ValueError(f"No PNG/WebP frames found in {from_frames_dir}")
        frames = [Image.open(p).convert("RGBA") for p in files]
        cell_w, cell_h = frames[0].size
        anchor_x = int(layer["anchorX"])
        anchor_y = int(layer["anchorY"])
    else:
        frames = _load_action_frames(pack_dir, doc, action_id)
        cell_w, cell_h = int(old_atlas["cellWidth"]), int(old_atlas["cellHeight"])
        anchor_x = int(layer["anchorX"])
        anchor_y = int(layer["anchorY"])

    x0 = y0 = 0
    new_w, new_h = cell_w, cell_h
    if crop_tight:
        x0, y0, new_w, new_h = _compute_tight_crop(frames, cell_w=cell_w, cell_h=cell_h, pad=pad)
        if (x0, y0, new_w, new_h) != (0, 0, cell_w, cell_h):
            frames = [im.crop((x0, y0, x0 + new_w, y0 + new_h)) for im in frames]
            anchor_x -= x0
            anchor_y -= y0

    # Grade frames in parallel if requested
    need_grade = (
        abs(exposure_ev) > 1e-4
        or abs(gamma - 1.0) > 1e-4
        or abs(highlight_compress) > 1e-4
        or abs(contrast - 1.0) > 1e-4
        or (unsharp_radius > 0 and unsharp_percent > 0)
    )
    if need_grade:
        def _do_grade(im: Image.Image) -> Image.Image:
            return _grade_frame(
                im,
                exposure_ev=exposure_ev,
                gamma=gamma,
                highlight_compress=highlight_compress,
                contrast=contrast,
                unsharp_radius=unsharp_radius,
                unsharp_percent=unsharp_percent,
                unsharp_threshold=unsharp_threshold,
            )
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            frames = list(pool.map(_do_grade, frames))

    # Decide whether to replace old atlas in place (exclusive owner) or promote to new modular atlas
    atlas_users = set(_actions_using_atlas(doc, old_atlas_key))
    owned_by_us = atlas_users <= ({action_id} | set(partner_ids))
    if owned_by_us:
        target_atlas_key = old_atlas_key
        old_strips = list(old_atlas.get("rowStrips") or [])
        prefix = f"act_{action_id}" if not old_strips else Path(old_strips[0]).stem.rsplit("_r", 1)[0]
    else:
        target_atlas_key = _unique_modular_atlas_key(doc, action_id)
        old_strips = []
        prefix = f"spritesheet_{target_atlas_key}"

    strip_cols = int(cols) if cols else (
        _atlas_columns(pack_dir, old_atlas) if old_atlas.get("rowStrips") else min(8, len(frames))
    )
    strip_cols = max(1, min(strip_cols, len(frames)))
    n_rows = math.ceil(len(frames) / strip_cols)
    digits = max(2, len(str(max(0, n_rows - 1))))

    # Encode strips into a temporary staging dir inside pack_dir, then swap atomically
    stage_dir = Path(tempfile.mkdtemp(prefix=f".patch_{action_id}_", dir=pack_dir))
    new_strip_names = [f"{prefix}_r{r:0{digits}d}.webp" for r in range(n_rows)]

    def _encode_row(r: int) -> Path:
        strip = Image.new("RGBA", (strip_cols * new_w, new_h), (0, 0, 0, 0))
        for c in range(strip_cols):
            fidx = r * strip_cols + c
            if fidx < len(frames):
                strip.paste(frames[fidx], (c * new_w, 0))
        out_p = stage_dir / new_strip_names[r]
        strip.save(
            out_p,
            "WEBP",
            quality=webp_quality,
            method=webp_method,
            lossless=lossless,
        )
        strip.close()
        return out_p

    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            list(pool.map(_encode_row, range(n_rows)))

        # Move newly encoded strips into pack_dir
        for name in new_strip_names:
            (stage_dir / name).replace(pack_dir / name)

        # Clean up any leftover extra strips from an owned atlas that shrank
        if owned_by_us:
            for old_name in old_strips:
                if old_name not in new_strip_names:
                    (pack_dir / old_name).unlink(missing_ok=True)

        # Update atlas entry
        new_atlas = {
            k: v for k, v in old_atlas.items()
            if k not in {"rowStrips", "columns", "rows"}
        }
        new_atlas["path"] = new_strip_names[0]
        new_atlas["cellWidth"] = new_w
        new_atlas["cellHeight"] = new_h
        new_atlas["rowStrips"] = new_strip_names
        doc["atlases"][target_atlas_key] = new_atlas

        # Update action (and partner actions)
        for aid in [action_id, *partner_ids]:
            a = doc["actions"][aid]
            a["frameCount"] = len(frames)
            al = a["layers"][0]
            al["atlas"] = target_atlas_key
            al["row"] = 0
            al["startColumn"] = 0
            al["anchorX"] = anchor_x
            al["anchorY"] = anchor_y
            # Adjust mirrored partner anchorX if flipped
            if aid != action_id and al.get("mirror"):
                al["anchorX"] = new_w - 1 - anchor_x

        # Atomic manifest write + full PetRegistry validation
        tmp_manifest = pack_dir / ".pet.json.patch.tmp"
        tmp_manifest.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp_manifest.replace(manifest_path)
        PetRegistry._load_definition(pack_dir, is_bundled=False)
    finally:
        for leftover in stage_dir.glob("*"):
            leftover.unlink(missing_ok=True)
        try:
            stage_dir.rmdir()
        except OSError:
            pass

    return {
        "action": action_id,
        "partners": partner_ids,
        "atlas": target_atlas_key,
        "old_cell": (cell_w, cell_h),
        "new_cell": (new_w, new_h),
        "crop_offset": (x0, y0),
        "anchor": (anchor_x, anchor_y),
        "frames": len(frames),
        "strips": len(new_strip_names),
        "cols": strip_cols,
        "disk_mb": round(sum((pack_dir / s).stat().st_size for s in new_strip_names) / 1048576, 2),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Modular single-action atlas patcher for DesktopCompanion packs.")
    parser.add_argument("--pack", required=True, type=Path, help="Path to pet pack directory containing pet.json")
    parser.add_argument("--action", required=True, help="Action ID to patch")
    parser.add_argument("--from-frames", type=Path, default=None, help="Optional directory of replacement PNG/WebP frames")
    parser.add_argument("--crop-tight", action="store_true", help="Losslessly crop unused transparent border across all frames")
    parser.add_argument("--pad", type=int, default=24, help="Safety transparent margin (px) for --crop-tight")
    parser.add_argument("--cols", type=int, default=None, help="Override frames per rowStrip")
    parser.add_argument("--exposure-ev", type=float, default=0.0, help="Exposure adjustment in EV stops (e.g. -0.15)")
    parser.add_argument("--gamma", type=float, default=1.0, help="Gamma exponent (>1 darkens midtones/reduces washout)")
    parser.add_argument("--highlight-compress", type=float, default=0.0, help="Highlight rolloff strength 0..1")
    parser.add_argument("--contrast", type=float, default=1.0, help="Contrast multiplier around 0.5")
    parser.add_argument("--unsharp-radius", type=float, default=0.0, help="Unsharp mask radius (px)")
    parser.add_argument("--unsharp-percent", type=int, default=0, help="Unsharp mask amount (%)")
    parser.add_argument("--unsharp-threshold", type=int, default=3, help="Unsharp mask threshold (levels)")
    parser.add_argument("--quality", type=int, default=90, help="WebP quality (default 90)")
    parser.add_argument("--lossless", action="store_true", help="Use lossless WebP")
    parser.add_argument("--workers", type=int, default=4, help="Parallel encoding workers")
    args = parser.parse_args(argv)

    result = patch_single_action(
        args.pack,
        args.action,
        from_frames_dir=args.from_frames,
        crop_tight=args.crop_tight,
        pad=args.pad,
        cols=args.cols,
        exposure_ev=args.exposure_ev,
        gamma=args.gamma,
        highlight_compress=args.highlight_compress,
        contrast=args.contrast,
        unsharp_radius=args.unsharp_radius,
        unsharp_percent=args.unsharp_percent,
        unsharp_threshold=args.unsharp_threshold,
        webp_quality=args.quality,
        lossless=args.lossless,
        workers=args.workers,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
