from __future__ import annotations

import hashlib
import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont


ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "white-state-v3"
BOUNDARY_PATH = STATE / "boundary" / "ziling-white-seated-boundary-192x208-v3.png"
DONORS = STATE / "veil-donors"
FRAME_ROOT = STATE / "runtime-frames" / "whiteSeatedVeil"
OUTPUT = STATE / "veil-action-review"
CELL = (192, 208)
DURATIONS = [280, 150, 180, 340, 280, 180, 150, 380]


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def actor_region_mask(kind: str) -> Image.Image:
    mask = Image.new("L", CELL, 0)
    draw = ImageDraw.Draw(mask)
    if kind == "chest":
        draw.polygon(
            [(61, 76), (92, 76), (100, 101), (108, 126), (105, 140), (87, 145), (70, 138), (61, 116)],
            fill=255,
        )
    else:
        # Moving sleeve/forearm from shoulder to wrist.
        draw.polygon(
            [(61, 76), (84, 76), (87, 92), (82, 111), (82, 139), (79, 159), (62, 161), (58, 133), (61, 102)],
            fill=255,
        )
        # Replace the old overlapping lap-hand position with the donor's clean
        # skirt/opposite-hand pixels, preventing a doubled hand.
        draw.polygon([(69, 103), (108, 102), (110, 138), (91, 146), (70, 135)], fill=255)
    return mask.filter(ImageFilter.GaussianBlur(0.55))


def raised_hand_mask(donor: Image.Image) -> Image.Image:
    data = np.asarray(donor, dtype=np.uint8)
    rgb = data[..., :3].astype(np.int16)
    alpha = data[..., 3]
    skin = (
        (rgb[..., 0] > 155)
        & (rgb[..., 0] > rgb[..., 1] * 1.055)
        & (rgb[..., 1] > 82)
        & (rgb[..., 2] > 72)
        & (alpha > 120)
    ).astype(np.uint8)
    roi = np.zeros_like(skin)
    roi[57:101, 67:94] = 1
    skin &= roi
    count, labels, stats, centroids = cv2.connectedComponentsWithStats(skin, 8)
    candidates: list[tuple[int, int]] = []
    for component in range(1, count):
        area = int(stats[component, cv2.CC_STAT_AREA])
        cx, cy = centroids[component]
        if area >= 45 and cx < 91 and cy > 61:
            candidates.append((area, component))
    if not candidates:
        raise ValueError("could not isolate the raised veil-adjusting hand")
    component = max(candidates)[1]
    selected = (labels == component).astype(np.uint8) * 255
    # Preserve the full anti-aliased hand contour around the reliable warm-skin
    # core without expanding far enough to borrow cheek pixels.
    selected = cv2.dilate(selected, np.ones((3, 3), np.uint8), iterations=1)
    result = Image.fromarray(selected, "L").filter(ImageFilter.GaussianBlur(0.55))
    return result


def apply_mask(base: Image.Image, donor: Image.Image, mask: Image.Image) -> Image.Image:
    return Image.composite(donor, base, mask)


def make_pose(boundary: Image.Image, donor: Image.Image, kind: str) -> tuple[Image.Image, Image.Image]:
    region = actor_region_mask(kind)
    result = apply_mask(boundary, donor, region)
    combined = region.copy()
    if kind != "chest":
        hand = raised_hand_mask(donor)
        result = apply_mask(result, donor, hand)
        combined = Image.fromarray(np.maximum(np.asarray(combined), np.asarray(hand)).astype(np.uint8), "L")
    return result, combined


def checker() -> Image.Image:
    result = Image.new("RGBA", CELL, (39, 38, 44, 255))
    draw = ImageDraw.Draw(result)
    for y in range(0, CELL[1], 8):
        for x in range(0, CELL[0], 8):
            if (x // 8 + y // 8) % 2:
                draw.rectangle((x, y, x + 7, y + 7), fill=(81, 79, 87, 255))
    return result


def review(frames: list[Image.Image], dark: bool) -> Image.Image:
    scale = 4
    columns = 4
    label_height = 40
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    board = Image.new("RGB", (columns * tile_width, 2 * tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
    for index, frame in enumerate(frames):
        left = (index % columns) * tile_width
        top = (index // columns) * tile_height
        duplicate = next((prior for prior in range(index) if hashes[prior] == hashes[index]), None)
        suffix = f" = f{duplicate:02d}" if duplicate is not None else " unique"
        draw.text((left + 8, top + 8), f"whiteSeatedVeil f{index:02d}{suffix}", font=font(18), fill=(245, 243, 248))
        background = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
        background.alpha_composite(frame)
        board.paste(
            background.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST),
            (left, top + label_height),
        )
    return board


def detail_review(frames: list[Image.Image]) -> Image.Image:
    crop_box = (54, 48, 130, 150)
    scale = 6
    columns = 8
    label_height = 34
    tile_width = (crop_box[2] - crop_box[0]) * scale
    tile_height = label_height + (crop_box[3] - crop_box[1]) * scale
    board = Image.new("RGB", (columns * tile_width, tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    for index, frame in enumerate(frames):
        left = index * tile_width
        draw.text((left + 6, 6), f"f{index:02d}", font=font(17), fill=(245, 243, 248))
        canvas = Image.new("RGBA", CELL, (230, 229, 234, 255))
        canvas.alpha_composite(frame)
        crop = canvas.convert("RGB").crop(crop_box).resize(
            ((crop_box[2] - crop_box[0]) * scale, (crop_box[3] - crop_box[1]) * scale),
            Image.Resampling.NEAREST,
        )
        board.paste(crop, (left, label_height))
    return board


def main() -> None:
    boundary = Image.open(BOUNDARY_PATH).convert("RGBA")
    donors = [
        Image.open(DONORS / "00-chest-normalized.png").convert("RGBA"),
        Image.open(DONORS / "01-approach-normalized.png").convert("RGBA"),
        Image.open(DONORS / "02-touch-normalized.png").convert("RGBA"),
    ]
    chest, chest_mask = make_pose(boundary, donors[0], "chest")
    approach, approach_mask = make_pose(boundary, donors[1], "approach")
    touch, touch_mask = make_pose(boundary, donors[2], "touch")
    frames = [boundary, chest, approach, touch, touch, approach, chest, boundary]
    masks = [Image.new("L", CELL, 0), chest_mask, approach_mask, touch_mask, touch_mask, approach_mask, chest_mask, Image.new("L", CELL, 0)]

    if frames[0].tobytes() != frames[-1].tobytes():
        raise ValueError("whiteSeatedVeil does not close on the state boundary")
    base_data = np.asarray(boundary, dtype=np.uint8)
    outside_counts: list[int] = []
    for frame, mask in zip(frames, masks):
        changed = np.any(np.asarray(frame, dtype=np.uint8) != base_data, axis=2)
        outside = changed & ~(np.asarray(mask, dtype=np.uint8) > 0)
        outside_counts.append(int(outside.sum()))
    if any(outside_counts):
        raise ValueError(f"whiteSeatedVeil changed pixels outside its local masks: {outside_counts}")
    if any(frame.getchannel("A").getpixel(point) for frame in frames for point in ((0, 0), (191, 0), (0, 207), (191, 207))):
        raise ValueError("whiteSeatedVeil touches a canvas corner")

    FRAME_ROOT.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for index, (frame, mask) in enumerate(zip(frames, masks)):
        frame.save(FRAME_ROOT / f"{index:02d}.png", optimize=True)
        mask.save(OUTPUT / f"mask-{index:02d}.png", optimize=True)
    frames[0].save(
        OUTPUT / "whiteSeatedVeil-animation-v3.webp",
        save_all=True,
        append_images=frames[1:],
        duration=DURATIONS,
        loop=0,
        lossless=True,
        method=6,
    )
    review(frames, False).save(OUTPUT / "ziling-white-veil-light-review-v3.jpg", quality=98, subsampling=0)
    review(frames, True).save(OUTPUT / "ziling-white-veil-edge-review-v3.png", optimize=True)
    detail_review(frames).save(OUTPUT / "ziling-white-veil-detail-review-v3.png", optimize=True)

    hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
    report = {
        "frameCount": len(frames),
        "uniquePixelFrames": len(set(hashes)),
        "durationMs": sum(DURATIONS),
        "boundaryExactAtBothEnds": frames[0].tobytes() == boundary.tobytes() == frames[-1].tobytes(),
        "changedPixelsOutsideLocalMasks": outside_counts,
        "alphaBoxes": [frame.getchannel("A").getbbox() for frame in frames],
        "hashes": hashes,
    }
    (OUTPUT / "ziling-white-veil-audit-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({key: report[key] for key in ("frameCount", "uniquePixelFrames", "durationMs", "boundaryExactAtBothEnds", "changedPixelsOutsideLocalMasks")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
