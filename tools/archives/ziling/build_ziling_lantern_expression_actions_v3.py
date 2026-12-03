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
FRAME_ROOT = STATE / "runtime-frames"
OUTPUT = STATE / "expression-actions-review"
CELL = (192, 208)
EYE_BOXES = ((73, 43, 96, 58), (96, 43, 119, 58))
MOUTH_BOX = (87, 64, 106, 76)
DURATIONS = {
    "lanternFarewellIdle": [360, 260, 300, 240, 110, 150, 320, 520],
    "lanternFarewellSmile": [300, 180, 220, 420, 280, 190, 180, 420],
    "lanternFarewellDowncast": [300, 180, 220, 280, 420, 320, 260, 220, 180, 440],
}


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def facial_mask(include_mouth: bool) -> Image.Image:
    mask = Image.new("L", CELL, 0)
    draw = ImageDraw.Draw(mask)
    for left, top, right, bottom in EYE_BOXES:
        draw.ellipse((left, top, right - 1, bottom - 1), fill=255)
    if include_mouth:
        draw.ellipse((MOUTH_BOX[0], MOUTH_BOX[1], MOUTH_BOX[2] - 1, MOUTH_BOX[3] - 1), fill=210)
    return mask.filter(ImageFilter.GaussianBlur(0.62))


def actor_variant(actor: Image.Image, donor: Image.Image, include_mouth: bool = False) -> tuple[Image.Image, Image.Image]:
    mask = facial_mask(include_mouth)
    result = Image.composite(donor, actor, mask)
    result.putalpha(actor.getchannel("A"))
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


def full_review(actions: dict[str, list[Image.Image]], dark: bool) -> Image.Image:
    scale = 3
    columns = 5
    label_height = 40
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    rows = sum((len(frames) + columns - 1) // columns for frames in actions.values())
    board = Image.new("RGB", (columns * tile_width, rows * tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    row_cursor = 0
    for action, frames in actions.items():
        hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
        for index, frame in enumerate(frames):
            left = index % columns * tile_width
            top = (row_cursor + index // columns) * tile_height
            duplicate = next((prior for prior in range(index) if hashes[prior] == hashes[index]), None)
            suffix = f" = f{duplicate:02d}" if duplicate is not None else " unique"
            draw.text((left + 7, top + 7), f"{action} f{index:02d}{suffix}", font=font(16), fill=(245, 243, 248))
            bg = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
            bg.alpha_composite(frame)
            board.paste(bg.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST), (left, top + label_height))
        row_cursor += (len(frames) + columns - 1) // columns
    return board


def face_review(actions: dict[str, list[Image.Image]]) -> Image.Image:
    crop_box = (65, 34, 127, 82)
    scale = 10
    columns = 10
    label_height = 34
    tile_width = (crop_box[2] - crop_box[0]) * scale
    tile_height = label_height + (crop_box[3] - crop_box[1]) * scale
    board = Image.new("RGB", (columns * tile_width, len(actions) * tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    for row, (action, frames) in enumerate(actions.items()):
        for index, frame in enumerate(frames):
            left = index * tile_width
            top = row * tile_height
            draw.text((left + 6, top + 6), f"{action} f{index:02d}", font=font(15), fill=(245, 243, 248))
            canvas = Image.new("RGBA", CELL, (230, 229, 234, 255))
            canvas.alpha_composite(frame)
            crop = canvas.convert("RGB").crop(crop_box).resize(((crop_box[2] - crop_box[0]) * scale, (crop_box[3] - crop_box[1]) * scale), Image.Resampling.NEAREST)
            board.paste(crop, (left, top + label_height))
    return board


def main() -> None:
    actor = Image.open(ACTOR_PATH).convert("RGBA")
    boundary = Image.open(BOUNDARY_PATH).convert("RGBA")
    ambient_low = Image.open(AMBIENT / "00-low.png").convert("RGBA")
    ambient_warm = Image.open(AMBIENT / "01-warm.png").convert("RGBA")
    ambient_shimmer = Image.open(AMBIENT / "02-shimmer.png").convert("RGBA")
    donor_smile = Image.open(DONORS / "01-soft-smile-normalized.png").convert("RGBA")
    donor_downcast = Image.open(DONORS / "02-downcast-normalized.png").convert("RGBA")
    donor_closed = Image.open(DONORS / "03-closed-normalized.png").convert("RGBA")
    smile_actor, smile_mask = actor_variant(actor, donor_smile, True)
    downcast_actor, downcast_mask = actor_variant(actor, donor_downcast, False)
    closed_actor, closed_mask = actor_variant(actor, donor_closed, False)

    low = boundary
    warm = compose(ambient_warm, actor)
    shimmer = compose(ambient_shimmer, actor)
    warm_smile = compose(ambient_warm, smile_actor)
    shimmer_smile = compose(ambient_shimmer, smile_actor)
    warm_downcast = compose(ambient_warm, downcast_actor)
    shimmer_downcast = compose(ambient_shimmer, downcast_actor)
    warm_closed = compose(ambient_warm, closed_actor)
    actions = {
        "lanternFarewellIdle": [low, warm, shimmer, warm, warm_closed, warm, low, low],
        "lanternFarewellSmile": [low, warm, warm_smile, shimmer_smile, warm_smile, warm, low, low],
        "lanternFarewellDowncast": [low, warm, warm_downcast, shimmer_downcast, warm_closed, warm_closed, shimmer_downcast, warm_downcast, warm, low],
    }

    allowed = np.asarray(Image.new("L", CELL, 0), dtype=np.uint8)
    ambient_allowed = np.asarray(ambient_low.getchannel("A"), dtype=np.uint8) > 0
    for mask in (smile_mask, downcast_mask, closed_mask):
        allowed = np.maximum(allowed, np.asarray(mask, dtype=np.uint8))
    allowed_bool = (allowed > 0) | ambient_allowed
    base = np.asarray(boundary, dtype=np.uint8)
    records: dict[str, object] = {}
    FRAME_ROOT.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for action, frames in actions.items():
        if frames[0].tobytes() != boundary.tobytes() or frames[-1].tobytes() != boundary.tobytes():
            raise ValueError(f"{action}: state boundary mismatch")
        outside: list[int] = []
        for frame in frames:
            changed = np.any(np.asarray(frame, dtype=np.uint8) != base, axis=2)
            outside.append(int(np.count_nonzero(changed & ~allowed_bool)))
        if any(outside):
            raise ValueError(f"{action}: pixels changed outside ambient/face windows: {outside}")
        directory = FRAME_ROOT / action
        directory.mkdir(parents=True, exist_ok=True)
        for index, frame in enumerate(frames):
            frame.save(directory / f"{index:02d}.png", optimize=True)
        frames[0].save(OUTPUT / f"{action}-animation-v3.webp", save_all=True, append_images=frames[1:], duration=DURATIONS[action], loop=0, lossless=True, method=6)
        hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
        records[action] = {
            "frameCount": len(frames),
            "uniquePixelFrames": len(set(hashes)),
            "durationMs": sum(DURATIONS[action]),
            "boundaryExactAtBothEnds": frames[0].tobytes() == boundary.tobytes() == frames[-1].tobytes(),
            "changedPixelsOutsideAmbientAndFaceWindows": outside,
            "hashes": hashes,
        }
    full_review(actions, False).save(OUTPUT / "ziling-lantern-expression-actions-light-review-v3.jpg", quality=98, subsampling=0)
    full_review(actions, True).save(OUTPUT / "ziling-lantern-expression-actions-edge-review-v3.png", optimize=True)
    face_review(actions).save(OUTPUT / "ziling-lantern-expression-actions-face-detail-v3.png", optimize=True)
    report = {"eyeBoxes": EYE_BOXES, "mouthBox": MOUTH_BOX, "actions": records}
    (OUTPUT / "ziling-lantern-expression-actions-audit-v3.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({action: {key: value for key, value in record.items() if key not in {"hashes", "changedPixelsOutsideAmbientAndFaceWindows"}} for action, record in records.items()}, ensure_ascii=False))


if __name__ == "__main__":
    main()
