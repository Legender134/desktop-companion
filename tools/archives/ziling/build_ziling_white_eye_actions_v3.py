from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont


ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "white-state-v3"
BOUNDARY_PATH = STATE / "boundary" / "ziling-white-seated-boundary-192x208-v3.png"
DONORS = STATE / "eye-donors"
FRAME_ROOT = STATE / "runtime-frames"
OUTPUT = STATE / "eye-actions-review"
CELL = (192, 208)
EYE_BOXES = ((77, 44, 99, 57), (98, 43, 121, 57))
DURATIONS = {
    "whiteSeatedIdle": [420, 320, 420, 110, 120, 420, 320, 540],
    "whiteSeatedGlance": [300, 170, 220, 360, 300, 190, 170, 420],
}


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def eye_mask() -> Image.Image:
    mask = Image.new("L", CELL, 0)
    draw = ImageDraw.Draw(mask)
    for left, top, right, bottom in EYE_BOXES:
        # The mask deliberately stops below the eyebrows and above the veil.
        draw.ellipse((left, top, right - 1, bottom - 1), fill=255)
    return mask.filter(ImageFilter.GaussianBlur(0.65))


def transplant_eyes(boundary: Image.Image, donor: Image.Image, mask: Image.Image) -> Image.Image:
    result = Image.composite(donor, boundary, mask)
    result.putalpha(boundary.getchannel("A"))
    return result


def checker() -> Image.Image:
    result = Image.new("RGBA", CELL, (39, 38, 44, 255))
    draw = ImageDraw.Draw(result)
    for y in range(0, CELL[1], 8):
        for x in range(0, CELL[0], 8):
            if (x // 8 + y // 8) % 2:
                draw.rectangle((x, y, x + 7, y + 7), fill=(81, 79, 87, 255))
    return result


def build_review(actions: dict[str, list[Image.Image]], dark: bool) -> Image.Image:
    scale = 4
    columns = 4
    label_height = 40
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    board = Image.new("RGB", (columns * tile_width, len(actions) * 2 * tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    label_font = font(18)
    for action_row, (action, frames) in enumerate(actions.items()):
        hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
        for index, frame in enumerate(frames):
            left = (index % columns) * tile_width
            top = (action_row * 2 + index // columns) * tile_height
            duplicate = next((prior for prior in range(index) if hashes[prior] == hashes[index]), None)
            suffix = f" = f{duplicate:02d}" if duplicate is not None else " unique"
            draw.text((left + 8, top + 8), f"{action} f{index:02d}{suffix}", font=label_font, fill=(245, 243, 248))
            background = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
            background.alpha_composite(frame)
            board.paste(
                background.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST),
                (left, top + label_height),
            )
    return board


def build_eye_review(actions: dict[str, list[Image.Image]]) -> Image.Image:
    crop_box = (68, 34, 129, 65)
    scale = 9
    columns = 8
    label_height = 34
    tile_width = (crop_box[2] - crop_box[0]) * scale
    tile_height = label_height + (crop_box[3] - crop_box[1]) * scale
    board = Image.new("RGB", (columns * tile_width, len(actions) * tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    for row, (action, frames) in enumerate(actions.items()):
        for index, frame in enumerate(frames):
            left = index * tile_width
            top = row * tile_height
            draw.text((left + 6, top + 6), f"{action} f{index:02d}", font=font(16), fill=(245, 243, 248))
            canvas = Image.new("RGBA", CELL, (230, 229, 234, 255))
            canvas.alpha_composite(frame)
            crop = canvas.convert("RGB").crop(crop_box).resize(
                ((crop_box[2] - crop_box[0]) * scale, (crop_box[3] - crop_box[1]) * scale),
                Image.Resampling.NEAREST,
            )
            board.paste(crop, (left, top + label_height))
    return board


def changed_outside_mask(boundary: Image.Image, frame: Image.Image, allowed: Image.Image) -> int:
    base = np.asarray(boundary, dtype=np.uint8)
    candidate = np.asarray(frame, dtype=np.uint8)
    changed = np.any(base != candidate, axis=2)
    outside = changed & ~(np.asarray(allowed, dtype=np.uint8) > 0)
    return int(outside.sum())


def main() -> None:
    boundary = Image.open(BOUNDARY_PATH).convert("RGBA")
    donor_neutral = Image.open(DONORS / "00-neutral-normalized.png").convert("RGBA")
    donor_blink = Image.open(DONORS / "01-blink-normalized.png").convert("RGBA")
    donor_glance = Image.open(DONORS / "02-viewerLeft-normalized.png").convert("RGBA")
    mask = eye_mask()
    allowed = mask.point(lambda value: 255 if value else 0)
    neutral = transplant_eyes(boundary, donor_neutral, mask)
    blink = transplant_eyes(boundary, donor_blink, mask)
    glance = transplant_eyes(boundary, donor_glance, mask)
    actions = {
        "whiteSeatedIdle": [boundary, neutral, boundary, blink, blink, boundary, neutral, boundary],
        "whiteSeatedGlance": [boundary, neutral, glance, glance, glance, neutral, boundary, boundary],
    }

    records: dict[str, object] = {}
    FRAME_ROOT.mkdir(parents=True, exist_ok=True)
    for action, frames in actions.items():
        action_dir = FRAME_ROOT / action
        action_dir.mkdir(parents=True, exist_ok=True)
        outside = [changed_outside_mask(boundary, frame, allowed) for frame in frames]
        if any(outside):
            raise ValueError(f"{action}: changed pixels outside eye mask: {outside}")
        if frames[0].tobytes() != boundary.tobytes() or frames[-1].tobytes() != boundary.tobytes():
            raise ValueError(f"{action}: resident boundary mismatch")
        for index, frame in enumerate(frames):
            frame.save(action_dir / f"{index:02d}.png", optimize=True)
        frames[0].save(
            OUTPUT / f"{action}-animation-v3.webp",
            save_all=True,
            append_images=frames[1:],
            duration=DURATIONS[action],
            loop=0,
            lossless=True,
            method=6,
        ) if OUTPUT.exists() else None
        hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
        records[action] = {
            "frameCount": len(frames),
            "uniquePixelFrames": len(set(hashes)),
            "durationMs": sum(DURATIONS[action]),
            "boundaryExactAtBothEnds": frames[0].tobytes() == boundary.tobytes() == frames[-1].tobytes(),
            "changedPixelsOutsideEyeMask": outside,
            "hashes": hashes,
        }

    OUTPUT.mkdir(parents=True, exist_ok=True)
    # Write previews after the directory exists; keep this separate from the
    # frame loop so no partial preview can masquerade as a completed action.
    for action, frames in actions.items():
        frames[0].save(
            OUTPUT / f"{action}-animation-v3.webp",
            save_all=True,
            append_images=frames[1:],
            duration=DURATIONS[action],
            loop=0,
            lossless=True,
            method=6,
        )
    build_review(actions, False).save(OUTPUT / "ziling-white-eye-actions-light-review-v3.jpg", quality=98, subsampling=0)
    build_review(actions, True).save(OUTPUT / "ziling-white-eye-actions-edge-review-v3.png", optimize=True)
    build_eye_review(actions).save(OUTPUT / "ziling-white-eye-actions-detail-v3.png", optimize=True)
    report = {"eyeBoxes": EYE_BOXES, "actions": records}
    (OUTPUT / "ziling-white-eye-actions-audit-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({action: {key: value for key, value in record.items() if key not in {"hashes", "changedPixelsOutsideEyeMask"}} for action, record in records.items()}, ensure_ascii=False))


if __name__ == "__main__":
    main()
