from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "lantern-state-v3"
ACTOR_PATH = STATE / "boundary" / "ziling-lantern-boundary-192x208-v3.png"
BOUNDARY_PATH = STATE / "state-boundary" / "ziling-lantern-state-boundary-192x208-v3.png"
DONORS = STATE / "turn-donors"
AMBIENT = STATE / "ambient"
FRAME_ROOT = STATE / "runtime-frames" / "lanternFarewellTurn"
OUTPUT = STATE / "turn-action-review"
CELL = (192, 208)
DURATIONS = [260, 160, 180, 210, 380, 280, 210, 180, 160, 360]


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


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


def review(frames: list[Image.Image], dark: bool) -> Image.Image:
    scale = 4
    columns = 5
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
        draw.text((left + 7, top + 7), f"lanternFarewellTurn f{index:02d}{suffix}", font=font(16), fill=(245, 243, 248))
        background = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
        background.alpha_composite(frame)
        board.paste(
            background.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST),
            (left, top + label_height),
        )
    return board


def detail_review(frames: list[Image.Image]) -> Image.Image:
    crop_box = (43, 0, 146, 145)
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
    quarter = Image.open(DONORS / "00-quarter-right-normalized.png").convert("RGBA")
    half = Image.open(DONORS / "01-half-right-normalized.png").convert("RGBA")
    farewell = Image.open(DONORS / "02-farewell-right-normalized.png").convert("RGBA")

    frames = [
        boundary,
        compose(warm, actor),
        compose(warm, quarter),
        compose(shimmer, half),
        compose(shimmer, farewell),
        compose(warm, farewell),
        compose(warm, half),
        compose(warm, quarter),
        compose(warm, actor),
        boundary,
    ]
    if frames[0].tobytes() != boundary.tobytes() or frames[-1].tobytes() != boundary.tobytes():
        raise ValueError("lanternFarewellTurn state boundary mismatch")
    corners = ((0, 0), (191, 0), (0, 207), (191, 207))
    if any(frame.getchannel("A").getpixel(point) for frame in frames for point in corners):
        raise ValueError("lanternFarewellTurn touches a canvas corner")

    # A full-body turn legitimately changes the actor silhouette. Ensure every
    # changed pixel stays inside the union of the lantern ambience and one of
    # the four approved actor silhouettes.
    allowed = np.asarray(low.getchannel("A"), dtype=np.uint8) > 0
    for approved_actor in (actor, quarter, half, farewell):
        allowed |= np.asarray(approved_actor.getchannel("A"), dtype=np.uint8) > 0
    base = np.asarray(boundary, dtype=np.uint8)
    outside_counts: list[int] = []
    for frame in frames:
        changed = np.any(np.asarray(frame, dtype=np.uint8) != base, axis=2)
        outside_counts.append(int(np.count_nonzero(changed & ~allowed)))
    if any(outside_counts):
        raise ValueError(f"lanternFarewellTurn changed outside approved silhouettes: {outside_counts}")

    FRAME_ROOT.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for index, frame in enumerate(frames):
        frame.save(FRAME_ROOT / f"{index:02d}.png", optimize=True)
    frames[0].save(
        OUTPUT / "lanternFarewellTurn-animation-v3.webp",
        save_all=True,
        append_images=frames[1:],
        duration=DURATIONS,
        loop=0,
        lossless=True,
        method=6,
    )
    review(frames, False).save(OUTPUT / "ziling-lantern-turn-light-review-v3.jpg", quality=98, subsampling=0)
    review(frames, True).save(OUTPUT / "ziling-lantern-turn-edge-review-v3.png", optimize=True)
    detail_review(frames).save(OUTPUT / "ziling-lantern-turn-detail-review-v3.png", optimize=True)
    hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
    report = {
        "frameCount": len(frames),
        "uniquePixelFrames": len(set(hashes)),
        "durationMs": sum(DURATIONS),
        "boundaryExactAtBothEnds": frames[0].tobytes() == boundary.tobytes() == frames[-1].tobytes(),
        "changedPixelsOutsideApprovedSilhouettes": outside_counts,
        "turnDirection": "viewer-right on ascent and exact reverse on return",
        "hashes": hashes,
    }
    (OUTPUT / "ziling-lantern-turn-audit-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({key: value for key, value in report.items() if key != "hashes"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
