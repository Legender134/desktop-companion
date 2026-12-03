from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont


ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "lantern-state-v3"
ACTOR_PATH = STATE / "boundary" / "ziling-lantern-boundary-192x208-v3.png"
BOUNDARY_PATH = STATE / "state-boundary" / "ziling-lantern-state-boundary-192x208-v3.png"
DONORS = STATE / "expression-donors"
AMBIENT = STATE / "ambient"
FRAME_ROOT = STATE / "runtime-frames" / "lanternFarewellTear"
OUTPUT = STATE / "tear-action-review"
CELL = (192, 208)
EYE_BOXES = ((73, 43, 96, 58), (96, 43, 119, 58))
DURATIONS = [280, 180, 220, 260, 320, 440, 320, 260, 220, 180, 180, 400]


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def eye_mask() -> Image.Image:
    mask = Image.new("L", CELL, 0)
    draw = ImageDraw.Draw(mask)
    for left, top, right, bottom in EYE_BOXES:
        draw.ellipse((left, top, right - 1, bottom - 1), fill=255)
    return mask.filter(ImageFilter.GaussianBlur(0.62))


def actor_variant(actor: Image.Image, donor: Image.Image) -> Image.Image:
    result = Image.composite(donor, actor, eye_mask())
    result.putalpha(actor.getchannel("A"))
    return result


def tear_layer(kind: str) -> Image.Image:
    """Draw a tiny authored tear at 8x and downsample for clean subpixel edges."""
    scale = 8
    layer = Image.new("RGBA", (CELL[0] * scale, CELL[1] * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    if kind == "glint":
        draw.ellipse((80.2 * scale, 55.7 * scale, 81.5 * scale, 57.0 * scale), fill=(204, 211, 255, 145))
        draw.ellipse((80.4 * scale, 55.8 * scale, 80.9 * scale, 56.3 * scale), fill=(255, 255, 255, 184))
    elif kind == "bead":
        draw.ellipse((80.0 * scale, 56.5 * scale, 81.8 * scale, 59.2 * scale), fill=(181, 194, 255, 170))
        draw.ellipse((80.3 * scale, 56.8 * scale, 80.9 * scale, 57.5 * scale), fill=(255, 255, 255, 205))
    elif kind == "drop":
        draw.polygon([(80.9 * scale, 57.4 * scale), (79.9 * scale, 61.3 * scale), (81.9 * scale, 61.3 * scale)], fill=(174, 188, 255, 138))
        draw.ellipse((79.9 * scale, 59.8 * scale, 81.9 * scale, 62.4 * scale), fill=(184, 197, 255, 174))
        draw.ellipse((80.2 * scale, 60.0 * scale, 80.9 * scale, 60.8 * scale), fill=(255, 255, 255, 198))
    else:
        raise ValueError(f"unknown tear kind: {kind}")
    return layer.resize(CELL, Image.Resampling.LANCZOS)


def add_tear(actor: Image.Image, kind: str) -> Image.Image:
    result = actor.copy()
    result.alpha_composite(tear_layer(kind))
    return result


def compose(ambient: Image.Image, actor: Image.Image) -> Image.Image:
    result = ambient.copy()
    result.alpha_composite(actor)
    return result


def checker() -> Image.Image:
    result = Image.new("RGBA", CELL, (39, 38, 44, 255))
    draw = ImageDraw.Draw(result)
    for y in range(0, CELL[1], 8):
        for x in range(0, CELL[0], 8):
            if (x // 8 + y // 8) % 2:
                draw.rectangle((x, y, x + 7, y + 7), fill=(81, 79, 87, 255))
    return result


def full_review(frames: list[Image.Image], dark: bool) -> Image.Image:
    scale = 3
    columns = 6
    label_height = 40
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    board = Image.new("RGB", (columns * tile_width, 2 * tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
    for index, frame in enumerate(frames):
        left = index % columns * tile_width
        top = index // columns * tile_height
        duplicate = next((prior for prior in range(index) if hashes[prior] == hashes[index]), None)
        suffix = f" = f{duplicate:02d}" if duplicate is not None else " unique"
        draw.text((left + 7, top + 7), f"lanternFarewellTear f{index:02d}{suffix}", font=font(16), fill=(245, 243, 248))
        bg = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
        bg.alpha_composite(frame)
        board.paste(bg.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST), (left, top + label_height))
    return board


def eye_review(frames: list[Image.Image]) -> Image.Image:
    crop_box = (67, 36, 125, 73)
    scale = 18
    label_height = 36
    tile_width = (crop_box[2] - crop_box[0]) * scale
    tile_height = label_height + (crop_box[3] - crop_box[1]) * scale
    board = Image.new("RGB", (len(frames) * tile_width, tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    for index, frame in enumerate(frames):
        left = index * tile_width
        draw.text((left + 6, 7), f"f{index:02d}", font=font(18), fill=(245, 243, 248))
        canvas = Image.new("RGBA", CELL, (40, 39, 45, 255))
        canvas.alpha_composite(frame)
        crop = canvas.convert("RGB").crop(crop_box).resize(((crop_box[2] - crop_box[0]) * scale, (crop_box[3] - crop_box[1]) * scale), Image.Resampling.NEAREST)
        board.paste(crop, (left, label_height))
    return board


def tear_key_review(frames: list[Image.Image]) -> Image.Image:
    selected = (3, 4, 5, 6)
    crop_box = (68, 38, 124, 72)
    scale = 24
    label_height = 44
    tile_width = (crop_box[2] - crop_box[0]) * scale
    tile_height = label_height + (crop_box[3] - crop_box[1]) * scale
    board = Image.new("RGB", (len(selected) * tile_width, tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    for column, frame_index in enumerate(selected):
        left = column * tile_width
        draw.text((left + 8, 8), f"f{frame_index:02d}", font=font(22), fill=(245, 243, 248))
        canvas = Image.new("RGBA", CELL, (40, 39, 45, 255))
        canvas.alpha_composite(frames[frame_index])
        crop = canvas.convert("RGB").crop(crop_box).resize(
            ((crop_box[2] - crop_box[0]) * scale, (crop_box[3] - crop_box[1]) * scale),
            Image.Resampling.NEAREST,
        )
        board.paste(crop, (left, label_height))
    return board


def main() -> None:
    actor = Image.open(ACTOR_PATH).convert("RGBA")
    boundary = Image.open(BOUNDARY_PATH).convert("RGBA")
    low = Image.open(AMBIENT / "00-low.png").convert("RGBA")
    warm = Image.open(AMBIENT / "01-warm.png").convert("RGBA")
    shimmer = Image.open(AMBIENT / "02-shimmer.png").convert("RGBA")
    downcast = actor_variant(actor, Image.open(DONORS / "02-downcast-normalized.png").convert("RGBA"))
    closed = actor_variant(actor, Image.open(DONORS / "03-closed-normalized.png").convert("RGBA"))
    downcast_glint = add_tear(downcast, "glint")
    downcast_bead = add_tear(downcast, "bead")
    closed_drop = add_tear(closed, "drop")
    frames = [
        boundary,
        compose(warm, actor),
        compose(warm, downcast),
        compose(shimmer, downcast_glint),
        compose(shimmer, downcast_bead),
        compose(shimmer, closed_drop),
        compose(warm, closed_drop),
        compose(warm, downcast_bead),
        compose(warm, downcast_glint),
        compose(warm, downcast),
        compose(low, actor),
        boundary,
    ]
    if frames[0].tobytes() != boundary.tobytes() or frames[-1].tobytes() != boundary.tobytes():
        raise ValueError("lanternFarewellTear state boundary mismatch")
    allowed = np.asarray(low.getchannel("A"), dtype=np.uint8) > 0
    # Audit the exact feathered transplant support, not merely its inner
    # ellipse; every non-zero mask pixel is still confined to the eye region.
    allowed_face = eye_mask().point(lambda value: 255 if value else 0)
    tear_support = np.zeros((CELL[1], CELL[0]), dtype=bool)
    for kind in ("glint", "bead", "drop"):
        tear_support |= np.asarray(tear_layer(kind).getchannel("A"), dtype=np.uint8) > 0
    allowed |= np.asarray(allowed_face, dtype=np.uint8) > 0
    allowed |= tear_support
    base = np.asarray(boundary, dtype=np.uint8)
    outside_counts: list[int] = []
    for frame in frames:
        changed = np.any(np.asarray(frame, dtype=np.uint8) != base, axis=2)
        outside_counts.append(int(np.count_nonzero(changed & ~allowed)))
    if any(outside_counts):
        raise ValueError(f"lanternFarewellTear changed outside ambient/eye/tear windows: {outside_counts}")
    corners = ((0, 0), (191, 0), (0, 207), (191, 207))
    if any(frame.getchannel("A").getpixel(point) for frame in frames for point in corners):
        raise ValueError("lanternFarewellTear touches a canvas corner")

    FRAME_ROOT.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for index, frame in enumerate(frames):
        frame.save(FRAME_ROOT / f"{index:02d}.png", optimize=True)
    frames[0].save(OUTPUT / "lanternFarewellTear-animation-v3.webp", save_all=True, append_images=frames[1:], duration=DURATIONS, loop=0, lossless=True, method=6)
    full_review(frames, False).save(OUTPUT / "ziling-lantern-tear-light-review-v3.jpg", quality=98, subsampling=0)
    full_review(frames, True).save(OUTPUT / "ziling-lantern-tear-edge-review-v3.png", optimize=True)
    eye_review(frames).save(OUTPUT / "ziling-lantern-tear-eye-detail-v3.png", optimize=True)
    tear_key_review(frames).save(OUTPUT / "ziling-lantern-tear-key-detail-v3.png", optimize=True)
    hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
    report = {
        "frameCount": len(frames),
        "uniquePixelFrames": len(set(hashes)),
        "durationMs": sum(DURATIONS),
        "boundaryExactAtBothEnds": frames[0].tobytes() == boundary.tobytes() == frames[-1].tobytes(),
        "tearEye": "canvas-left",
        "tearKinds": ["none", "none", "none", "glint", "bead", "drop", "drop", "bead", "glint", "none", "none", "none"],
        "changedPixelsOutsideAmbientEyeAndTearWindows": outside_counts,
        "hashes": hashes,
    }
    (OUTPUT / "ziling-lantern-tear-audit-v3.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("frameCount", "uniquePixelFrames", "durationMs", "boundaryExactAtBothEnds", "tearEye", "changedPixelsOutsideAmbientEyeAndTearWindows")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
