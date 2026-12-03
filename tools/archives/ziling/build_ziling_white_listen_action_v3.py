from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont


ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "white-state-v3"
BOUNDARY_PATH = STATE / "boundary" / "ziling-white-seated-boundary-192x208-v3.png"
DONOR_PATH = STATE / "eye-donors" / "00-neutral-normalized.png"
FRAME_ROOT = STATE / "runtime-frames" / "whiteSeatedListen"
OUTPUT = STATE / "listen-action-review"
CELL = (192, 208)
UPSCALE = 8
DURATIONS = [280, 160, 180, 420, 320, 180, 160, 420]
EYES = (
    {"box": (77, 43, 100, 58), "centre": (88.0, 50.5), "radius": (7.6, 4.2)},
    {"box": (98, 42, 122, 58), "centre": (110.0, 50.3), "radius": (7.8, 4.2)},
)


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def eye_mask() -> Image.Image:
    mask = Image.new("L", CELL, 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse((77, 44, 98, 56), fill=255)
    draw.ellipse((98, 43, 120, 56), fill=255)
    return mask.filter(ImageFilter.GaussianBlur(0.65))


def transplant_open_eyes(boundary: Image.Image, donor: Image.Image) -> tuple[Image.Image, Image.Image]:
    mask = eye_mask()
    result = Image.composite(donor, boundary, mask)
    result.putalpha(boundary.getchannel("A"))
    return result, mask


def warp_eye(frame: Image.Image, eye: dict[str, object], dy: float) -> Image.Image:
    left, top, right, bottom = eye["box"]  # type: ignore[misc]
    centre_x, centre_y = eye["centre"]  # type: ignore[misc]
    radius_x, radius_y = eye["radius"]  # type: ignore[misc]
    crop = np.asarray(frame.crop((left, top, right, bottom)), dtype=np.uint8)
    source = cv2.resize(crop, ((right - left) * UPSCALE, (bottom - top) * UPSCALE), interpolation=cv2.INTER_CUBIC)
    height, width = source.shape[:2]
    yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
    cx = (centre_x - left) * UPSCALE
    cy = (centre_y - top) * UPSCALE
    distance = np.sqrt(((xx - cx) / (radius_x * UPSCALE)) ** 2 + ((yy - cy) / (radius_y * UPSCALE)) ** 2)
    weight = np.zeros_like(distance, dtype=np.float32)
    inside = distance < 1.0
    weight[inside] = np.cos(distance[inside] * math.pi / 2.0) ** 2
    warped = cv2.remap(
        source,
        xx,
        yy - dy * UPSCALE * weight,
        interpolation=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REFLECT_101,
    )
    blend = np.zeros_like(distance, dtype=np.float32)
    blend[distance <= 0.70] = 1.0
    taper = (distance > 0.70) & (distance < 1.0)
    blend[taper] = 0.5 + 0.5 * np.cos((distance[taper] - 0.70) / 0.30 * math.pi)
    merged = warped.astype(np.float32) * blend[..., None] + source.astype(np.float32) * (1.0 - blend[..., None])
    merged = np.clip(np.rint(merged), 0, 255).astype(np.uint8)
    reduced = cv2.resize(merged, (right - left, bottom - top), interpolation=cv2.INTER_LANCZOS4)
    result = frame.copy()
    result.paste(Image.fromarray(reduced, "RGBA"), (left, top))
    result.putalpha(frame.getchannel("A"))
    return result


def make_upward(open_eyes: Image.Image, dy: float) -> Image.Image:
    result = open_eyes.copy()
    for eye in EYES:
        result = warp_eye(result, eye, dy)
    return result


def allowed_mask(transplant_mask: Image.Image) -> Image.Image:
    allowed = transplant_mask.point(lambda value: 255 if value else 0)
    draw = ImageDraw.Draw(allowed)
    for eye in EYES:
        left, top, right, bottom = eye["box"]  # type: ignore[misc]
        draw.rectangle((left, top, right - 1, bottom - 1), fill=255)
    return allowed


def checker() -> Image.Image:
    result = Image.new("RGBA", CELL, (39, 38, 44, 255))
    draw = ImageDraw.Draw(result)
    for y in range(0, CELL[1], 8):
        for x in range(0, CELL[0], 8):
            if (x // 8 + y // 8) % 2:
                draw.rectangle((x, y, x + 7, y + 7), fill=(81, 79, 87, 255))
    return result


def full_review(frames: list[Image.Image], dark: bool) -> Image.Image:
    scale = 4
    columns = 4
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
        draw.text((left + 8, top + 8), f"whiteSeatedListen f{index:02d}{suffix}", font=font(18), fill=(245, 243, 248))
        background = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
        background.alpha_composite(frame)
        board.paste(background.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST), (left, top + label_height))
    return board


def eye_review(frames: list[Image.Image]) -> Image.Image:
    crop_box = (68, 34, 129, 65)
    scale = 12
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
    donor = Image.open(DONOR_PATH).convert("RGBA")
    open_eyes, transplant_mask = transplant_open_eyes(boundary, donor)
    upward_mid = make_upward(open_eyes, -0.75)
    upward_max = make_upward(open_eyes, -1.45)
    frames = [boundary, open_eyes, upward_mid, upward_max, upward_max, upward_mid, open_eyes, boundary]
    allowed = np.asarray(allowed_mask(transplant_mask), dtype=np.uint8) > 0
    base = np.asarray(boundary, dtype=np.uint8)
    outside_counts: list[int] = []
    changed_counts: list[int] = []
    for frame in frames:
        changed = np.any(np.asarray(frame, dtype=np.uint8) != base, axis=2)
        outside_counts.append(int(np.count_nonzero(changed & ~allowed)))
        changed_counts.append(int(np.count_nonzero(changed)))
    if any(outside_counts):
        raise ValueError(f"whiteSeatedListen changed outside eye windows: {outside_counts}")
    if frames[0].tobytes() != boundary.tobytes() or frames[-1].tobytes() != boundary.tobytes():
        raise ValueError("whiteSeatedListen resident boundary mismatch")
    corners = ((0, 0), (191, 0), (0, 207), (191, 207))
    if any(frame.getchannel("A").getpixel(point) for frame in frames for point in corners):
        raise ValueError("whiteSeatedListen touches a canvas corner")

    FRAME_ROOT.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for index, frame in enumerate(frames):
        frame.save(FRAME_ROOT / f"{index:02d}.png", optimize=True)
    frames[0].save(
        OUTPUT / "whiteSeatedListen-animation-v3.webp",
        save_all=True,
        append_images=frames[1:],
        duration=DURATIONS,
        loop=0,
        lossless=True,
        method=6,
    )
    full_review(frames, False).save(OUTPUT / "ziling-white-listen-light-review-v3.jpg", quality=98, subsampling=0)
    full_review(frames, True).save(OUTPUT / "ziling-white-listen-edge-review-v3.png", optimize=True)
    eye_review(frames).save(OUTPUT / "ziling-white-listen-eye-detail-v3.png", optimize=True)

    hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
    report = {
        "frameCount": len(frames),
        "uniquePixelFrames": len(set(hashes)),
        "durationMs": sum(DURATIONS),
        "boundaryExactAtBothEnds": frames[0].tobytes() == boundary.tobytes() == frames[-1].tobytes(),
        "eyeDisplacementPixels": [0.0, 0.0, -0.75, -1.45, -1.45, -0.75, 0.0, 0.0],
        "changedPixels": changed_counts,
        "changedPixelsOutsideEyeWindows": outside_counts,
        "alphaMatchesBoundary": all(frame.getchannel("A").tobytes() == boundary.getchannel("A").tobytes() for frame in frames),
        "hashes": hashes,
    }
    (OUTPUT / "ziling-white-listen-audit-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({key: report[key] for key in (
        "frameCount", "uniquePixelFrames", "durationMs", "boundaryExactAtBothEnds",
        "changedPixelsOutsideEyeWindows", "alphaMatchesBoundary",
    )}, ensure_ascii=False))


if __name__ == "__main__":
    main()
