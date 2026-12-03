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
DONORS = STATE / "wipe-donors"
AMBIENT = STATE / "ambient"
FRAME_ROOT = STATE / "runtime-frames" / "lanternFarewellWipe"
OUTPUT = STATE / "wipe-action-review"
CELL = (192, 208)
DURATIONS = [260, 160, 180, 180, 240, 320, 220, 180, 180, 160, 180, 360]


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def pose_mask(kind: str) -> Image.Image:
    mask = Image.new("L", CELL, 0)
    draw = ImageDraw.Draw(mask)
    # Canvas-left shoulder, sleeve and forearm. The narrow shoulder seam sits
    # inside the feather mantle rather than cutting across its outer contour.
    draw.polygon(
        [(49, 68), (76, 67), (84, 80), (82, 98), (87, 115),
         (90, 132), (78, 143), (60, 137), (49, 116), (46, 91)],
        fill=255,
    )
    # Remove the original two-hand overlap and borrow the donor's single
    # stationary canvas-right hand plus clean garment pixels.
    draw.polygon([(70, 101), (116, 101), (117, 128), (98, 134), (73, 129)], fill=255)
    if kind == "chest":
        draw.polygon([(60, 65), (79, 62), (85, 75), (82, 92), (69, 98), (59, 87)], fill=255)
    elif kind == "approach":
        draw.polygon([(64, 35), (87, 34), (90, 54), (83, 72), (68, 73), (60, 55)], fill=255)
    elif kind == "touch":
        draw.polygon([(62, 34), (86, 33), (89, 54), (82, 72), (66, 71), (59, 52)], fill=255)
    else:
        raise ValueError(f"unknown wipe pose kind: {kind}")
    mask = mask.filter(ImageFilter.GaussianBlur(0.55))
    return mask


def actor_pose(actor: Image.Image, donor: Image.Image, kind: str) -> tuple[Image.Image, Image.Image]:
    mask = pose_mask(kind)
    result = Image.composite(donor, actor, mask)
    return result, mask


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
        draw.text((left + 7, top + 7), f"lanternFarewellWipe f{index:02d}{suffix}", font=font(16), fill=(245, 243, 248))
        bg = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
        bg.alpha_composite(frame)
        board.paste(bg.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST), (left, top + label_height))
    return board


def detail_review(frames: list[Image.Image]) -> Image.Image:
    crop_box = (45, 28, 125, 140)
    scale = 7
    label_height = 34
    tile_width = (crop_box[2] - crop_box[0]) * scale
    tile_height = label_height + (crop_box[3] - crop_box[1]) * scale
    board = Image.new("RGB", (len(frames) * tile_width, tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    for index, frame in enumerate(frames):
        left = index * tile_width
        draw.text((left + 6, 6), f"f{index:02d}", font=font(17), fill=(245, 243, 248))
        canvas = Image.new("RGBA", CELL, (230, 229, 234, 255))
        canvas.alpha_composite(frame)
        crop = canvas.convert("RGB").crop(crop_box).resize(((crop_box[2] - crop_box[0]) * scale, (crop_box[3] - crop_box[1]) * scale), Image.Resampling.NEAREST)
        board.paste(crop, (left, label_height))
    return board


def main() -> None:
    actor = Image.open(ACTOR_PATH).convert("RGBA")
    boundary = Image.open(BOUNDARY_PATH).convert("RGBA")
    low = Image.open(AMBIENT / "00-low.png").convert("RGBA")
    warm = Image.open(AMBIENT / "01-warm.png").convert("RGBA")
    shimmer = Image.open(AMBIENT / "02-shimmer.png").convert("RGBA")
    donors = {
        "chest": Image.open(DONORS / "00-chest-normalized.png").convert("RGBA"),
        "approach": Image.open(DONORS / "01-approach-normalized.png").convert("RGBA"),
        "touch": Image.open(DONORS / "02-touch-normalized.png").convert("RGBA"),
    }
    chest, chest_mask = actor_pose(actor, donors["chest"], "chest")
    approach, approach_mask = actor_pose(actor, donors["approach"], "approach")
    touch, touch_mask = actor_pose(actor, donors["touch"], "touch")
    frames = [
        boundary,
        compose(warm, actor),
        compose(warm, chest),
        compose(shimmer, approach),
        compose(shimmer, touch),
        compose(shimmer, touch),
        compose(warm, touch),
        compose(warm, approach),
        compose(warm, chest),
        compose(warm, actor),
        compose(low, actor),
        boundary,
    ]
    masks = [
        Image.new("L", CELL, 0), Image.new("L", CELL, 0), chest_mask,
        approach_mask, touch_mask, touch_mask, touch_mask, approach_mask,
        chest_mask, Image.new("L", CELL, 0), Image.new("L", CELL, 0),
        Image.new("L", CELL, 0),
    ]
    if frames[0].tobytes() != boundary.tobytes() or frames[-1].tobytes() != boundary.tobytes():
        raise ValueError("lanternFarewellWipe state boundary mismatch")
    ambient_allowed = np.asarray(low.getchannel("A"), dtype=np.uint8) > 0
    base = np.asarray(boundary, dtype=np.uint8)
    outside_counts: list[int] = []
    for frame, mask in zip(frames, masks):
        changed = np.any(np.asarray(frame, dtype=np.uint8) != base, axis=2)
        allowed = ambient_allowed | (np.asarray(mask, dtype=np.uint8) > 0)
        outside_counts.append(int(np.count_nonzero(changed & ~allowed)))
    if any(outside_counts):
        raise ValueError(f"lanternFarewellWipe changed outside local masks: {outside_counts}")
    corners = ((0, 0), (191, 0), (0, 207), (191, 207))
    if any(frame.getchannel("A").getpixel(point) for frame in frames for point in corners):
        raise ValueError("lanternFarewellWipe touches a canvas corner")

    FRAME_ROOT.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for index, (frame, mask) in enumerate(zip(frames, masks)):
        frame.save(FRAME_ROOT / f"{index:02d}.png", optimize=True)
        mask.save(OUTPUT / f"mask-{index:02d}.png", optimize=True)
    frames[0].save(OUTPUT / "lanternFarewellWipe-animation-v3.webp", save_all=True, append_images=frames[1:], duration=DURATIONS, loop=0, lossless=True, method=6)
    full_review(frames, False).save(OUTPUT / "ziling-lantern-wipe-light-review-v3.jpg", quality=98, subsampling=0)
    full_review(frames, True).save(OUTPUT / "ziling-lantern-wipe-edge-review-v3.png", optimize=True)
    detail_review(frames).save(OUTPUT / "ziling-lantern-wipe-detail-review-v3.png", optimize=True)
    hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
    report = {
        "frameCount": len(frames),
        "uniquePixelFrames": len(set(hashes)),
        "durationMs": sum(DURATIONS),
        "boundaryExactAtBothEnds": frames[0].tobytes() == boundary.tobytes() == frames[-1].tobytes(),
        "changedPixelsOutsideAmbientAndLocalMasks": outside_counts,
        "hashes": hashes,
    }
    (OUTPUT / "ziling-lantern-wipe-audit-v3.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("frameCount", "uniquePixelFrames", "durationMs", "boundaryExactAtBothEnds", "changedPixelsOutsideAmbientAndLocalMasks")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
