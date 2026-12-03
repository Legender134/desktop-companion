from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont


ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "white-state-v3"
BOUNDARY_PATH = STATE / "boundary" / "ziling-white-seated-boundary-192x208-v3.png"
DONORS = STATE / "pendant-donors"
FRAME_ROOT = STATE / "runtime-frames" / "whiteSeatedPendant"
OUTPUT = STATE / "pendant-action-review"
CELL = (192, 208)
DURATIONS = [280, 150, 180, 340, 280, 180, 150, 380]


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def actor_region_mask(kind: str) -> Image.Image:
    """Keep the edit on the canvas-right arm plus its vacated lap-hand area."""
    mask = Image.new("L", CELL, 0)
    draw = ImageDraw.Draw(mask)
    if kind == "chest":
        draw.polygon(
            [(101, 72), (126, 72), (136, 88), (139, 117), (135, 141),
             (117, 148), (97, 140), (88, 127), (90, 108), (102, 100)],
            fill=255,
        )
    else:
        draw.polygon(
            [(99, 69), (126, 69), (136, 87), (139, 119), (135, 142),
             (119, 149), (101, 141), (94, 126), (96, 101)],
            fill=255,
        )
    # Replace the old two-hand overlap with the donor's single stationary hand
    # and skirt pixels; this prevents a doubled or ghost hand on the lap.
    draw.polygon([(79, 102), (122, 102), (123, 139), (105, 147), (82, 137)], fill=255)

    # Face and eyes are identity-locked. The raised fingers remain below this
    # cutoff in the normalized donors, so no valid gesture pixels are removed.
    draw.rectangle((0, 0, 191, 67), fill=0)
    mask = mask.filter(ImageFilter.GaussianBlur(0.55))
    # Re-apply the hard identity lock after feathering so the blur cannot leak
    # a one-pixel edit into the face rows.
    ImageDraw.Draw(mask).rectangle((0, 0, 191, 67), fill=0)
    return mask


def make_pose(boundary: Image.Image, donor: Image.Image, kind: str) -> tuple[Image.Image, Image.Image]:
    mask = actor_region_mask(kind)
    return Image.composite(donor, boundary, mask), mask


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
        draw.text((left + 8, top + 8), f"whiteSeatedPendant f{index:02d}{suffix}", font=font(18), fill=(245, 243, 248))
        background = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
        background.alpha_composite(frame)
        board.paste(
            background.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST),
            (left, top + label_height),
        )
    return board


def detail_review(frames: list[Image.Image]) -> Image.Image:
    crop_box = (68, 48, 142, 151)
    scale = 6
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
    masks = [
        Image.new("L", CELL, 0), chest_mask, approach_mask, touch_mask,
        touch_mask, approach_mask, chest_mask, Image.new("L", CELL, 0),
    ]

    if frames[0].tobytes() != frames[-1].tobytes():
        raise ValueError("whiteSeatedPendant does not close on the state boundary")
    base_data = np.asarray(boundary, dtype=np.uint8)
    outside_counts: list[int] = []
    for frame, mask in zip(frames, masks):
        changed = np.any(np.asarray(frame, dtype=np.uint8) != base_data, axis=2)
        outside = changed & ~(np.asarray(mask, dtype=np.uint8) > 0)
        outside_counts.append(int(outside.sum()))
    if any(outside_counts):
        raise ValueError(f"whiteSeatedPendant changed pixels outside its local masks: {outside_counts}")
    corners = ((0, 0), (191, 0), (0, 207), (191, 207))
    if any(frame.getchannel("A").getpixel(point) for frame in frames for point in corners):
        raise ValueError("whiteSeatedPendant touches a canvas corner")

    FRAME_ROOT.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for index, (frame, mask) in enumerate(zip(frames, masks)):
        frame.save(FRAME_ROOT / f"{index:02d}.png", optimize=True)
        mask.save(OUTPUT / f"mask-{index:02d}.png", optimize=True)
    frames[0].save(
        OUTPUT / "whiteSeatedPendant-animation-v3.webp",
        save_all=True,
        append_images=frames[1:],
        duration=DURATIONS,
        loop=0,
        lossless=True,
        method=6,
    )
    review(frames, False).save(OUTPUT / "ziling-white-pendant-light-review-v3.jpg", quality=98, subsampling=0)
    review(frames, True).save(OUTPUT / "ziling-white-pendant-edge-review-v3.png", optimize=True)
    detail_review(frames).save(OUTPUT / "ziling-white-pendant-detail-review-v3.png", optimize=True)

    hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
    report = {
        "frameCount": len(frames),
        "uniquePixelFrames": len(set(hashes)),
        "durationMs": sum(DURATIONS),
        "boundaryExactAtBothEnds": frames[0].tobytes() == boundary.tobytes() == frames[-1].tobytes(),
        "changedPixelsOutsideLocalMasks": outside_counts,
        "faceRows0To67Exact": all(
            np.array_equal(np.asarray(frame)[:68], base_data[:68]) for frame in frames
        ),
        "alphaBoxes": [frame.getchannel("A").getbbox() for frame in frames],
        "hashes": hashes,
    }
    (OUTPUT / "ziling-white-pendant-audit-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({key: report[key] for key in (
        "frameCount", "uniquePixelFrames", "durationMs", "boundaryExactAtBothEnds",
        "changedPixelsOutsideLocalMasks", "faceRows0To67Exact",
    )}, ensure_ascii=False))


if __name__ == "__main__":
    main()
