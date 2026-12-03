from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import cv2
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
GATE = ASSET / "quality-gate-v3"
SOURCE = GATE / "sources" / "sleeve-settle-source-green-v3.png"
SYSTEM_ALPHA_SOURCE = GATE / "sources" / "sleeve-settle-source-alpha-contract-v3.png"
MASTER = ASSET / "identity-master-v4" / "ziling-main-neutral-192x208-v4a.png"
FRAME_ROOT = GATE / "runtime-frames" / "sleeveSettle"
OUTPUT = GATE / "sleeve-settle-review-v3"
DONORS = OUTPUT / "normalized-donors"
CELL = (192, 208)
FOOTLINE = 202
DURATIONS = [260, 130, 170, 260, 140, 160, 180, 230, 150, 320]


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def chroma_to_rgba(image: Image.Image) -> Image.Image:
    rgba = np.asarray(image.convert("RGBA"), dtype=np.uint8).copy()
    rgb = rgba[..., :3].astype(np.float32)
    dominance = rgb[..., 1] - np.maximum(rgb[..., 0], rgb[..., 2])
    alpha = np.clip((150.0 - dominance) / 120.0 * 255.0, 0.0, 255.0)
    alpha[dominance >= 150.0] = 0.0
    alpha[dominance <= 30.0] = 255.0
    rgba[..., 3] = np.rint(alpha).astype(np.uint8)
    edge = (rgba[..., 3] > 0) & (rgba[..., 3] < 255)
    maximum_rb = np.maximum(rgba[..., 0], rgba[..., 2])
    rgba[..., 1][edge] = np.minimum(rgba[..., 1][edge], maximum_rb[edge])
    rgba[rgba[..., 3] == 0, :3] = 0
    return remap_sleeve_palette(Image.fromarray(rgba, "RGBA"))


def remap_sleeve_palette(image: Image.Image) -> Image.Image:
    """Map generated cyan highlights into the locked violet-blue palette."""

    rgba = np.asarray(image.convert("RGBA"), dtype=np.uint8).copy()
    # Image generation introduced cyan-green cloth highlights that are not in
    # the v4a master or episode-79 palette. Remap only those hues to restrained
    # blue-violet while preserving value, saturation, alpha and gold trim.
    hsv = cv2.cvtColor(rgba[..., :3], cv2.COLOR_RGB2HSV)
    hue = hsv[..., 0]
    saturation = hsv[..., 1]
    teal = (rgba[..., 3] > 0) & (hue >= 62) & (hue <= 105) & (saturation >= 45)
    hsv[..., 0][teal] = np.clip(126 + (hue[teal].astype(np.int16) - 62) // 5, 126, 136).astype(np.uint8)
    rgba[..., :3] = cv2.cvtColor(hsv, cv2.COLOR_HSV2RGB)
    return Image.fromarray(rgba, "RGBA")


def normalize(image: Image.Image) -> Image.Image:
    box = image.getchannel("A").getbbox()
    if box is None:
        raise ValueError("empty sleeve donor")
    subject = image.crop(box)
    scale = min(198 / subject.height, 184 / subject.width)
    resized = subject.resize(
        (round(subject.width * scale), round(subject.height * scale)),
        Image.Resampling.LANCZOS,
    )
    frame = Image.new("RGBA", CELL, (0, 0, 0, 0))
    frame.alpha_composite(resized, ((CELL[0] - resized.width) // 2, FOOTLINE - resized.height))
    return frame


def sleeve_masks(master: Image.Image) -> tuple[Image.Image, Image.Image]:
    active = Image.new("L", CELL, 0)
    draw = ImageDraw.Draw(active)
    draw.polygon([(45, 82), (77, 86), (73, 194), (35, 194), (29, 151), (36, 108)], fill=255)
    draw.polygon([(147, 82), (115, 86), (119, 194), (157, 194), (163, 151), (156, 108)], fill=255)
    active = active.filter(ImageFilter.GaussianBlur(0.65))

    protected = Image.new("L", CELL, 0)
    protect_draw = ImageDraw.Draw(protected)
    protect_draw.rectangle((38, 0, 154, 94), fill=255)
    protect_draw.polygon([(61, 82), (131, 82), (130, 194), (62, 194)], fill=255)
    protect_draw.rectangle((72, 72, 120, 202), fill=255)
    master_data = np.asarray(master, dtype=np.uint8)
    alpha = master_data[..., 3]
    luminance = master_data[..., :3].mean(axis=2)
    dark_hair = (alpha >= 175) & (luminance < 105)
    protected_data = np.asarray(protected, dtype=np.uint8).copy()
    protected_data[dark_hair] = 255
    protected = Image.fromarray(protected_data, "L").filter(ImageFilter.GaussianBlur(0.45))
    return active, protected


def self_warp_sleeves(master: Image.Image, amplitude: float) -> Image.Image:
    """Sway v4a's own sleeve pixels while keeping their inner attachment fixed."""

    scale = 6
    source = np.asarray(
        master.resize((CELL[0] * scale, CELL[1] * scale), Image.Resampling.LANCZOS),
        dtype=np.uint8,
    )
    height, width = source.shape[:2]
    yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
    x = xx / scale
    y = yy / scale

    vertical = np.zeros_like(x, dtype=np.float32)
    inside_y = (y > 82.0) & (y < 194.0)
    vertical[inside_y] = np.sin((y[inside_y] - 82.0) / 112.0 * np.pi) ** 1.35

    left_horizontal = np.clip((78.0 - x) / 34.0, 0.0, 1.0)
    right_horizontal = np.clip((x - 114.0) / 34.0, 0.0, 1.0)
    left_weight = vertical * left_horizontal * (x < 78.0)
    right_weight = vertical * right_horizontal * (x > 114.0)

    # Destination-to-source maps: positive source offset moves the left sleeve
    # outward; negative source offset moves the right sleeve outward.
    map_x = xx + amplitude * scale * left_weight - amplitude * scale * right_weight
    map_y = yy
    warped = cv2.remap(
        source,
        map_x,
        map_y,
        interpolation=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(0, 0, 0, 0),
    )
    warped_image = Image.fromarray(warped, "RGBA").resize(CELL, Image.Resampling.LANCZOS)

    active, protected = sleeve_masks(master)
    result = Image.composite(warped_image, master, active)
    result = Image.composite(master, result, protected)
    return result


def transplant_sleeves(master: Image.Image, donor: Image.Image) -> Image.Image:
    active, protected = sleeve_masks(master)
    result = Image.composite(donor, master, active)
    result = Image.composite(master, result, protected)
    return result


def allowed_change_mask(master: Image.Image) -> Image.Image:
    active, _ = sleeve_masks(master)
    return active.point(lambda value: 255 if value else 0)


def changed_outside_allowed(master: Image.Image, frame: Image.Image, allowed: Image.Image) -> int:
    left = np.asarray(master, dtype=np.uint8)
    right = np.asarray(frame, dtype=np.uint8)
    changed = np.any(left != right, axis=2)
    return int(np.count_nonzero(changed & (np.asarray(allowed, dtype=np.uint8) == 0)))


def checker() -> Image.Image:
    result = Image.new("RGBA", CELL, (36, 35, 40, 255))
    draw = ImageDraw.Draw(result)
    for y in range(0, CELL[1], 8):
        for x in range(0, CELL[0], 8):
            color = (36, 35, 40, 255) if (x // 8 + y // 8) % 2 == 0 else (79, 77, 85, 255)
            draw.rectangle((x, y, x + 7, y + 7), fill=color)
    return result


def build_review(frames: list[Image.Image], *, dark: bool) -> Image.Image:
    scale = 4
    columns = 5
    label_height = 42
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    sheet = Image.new("RGB", (columns * tile_width, 2 * tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(sheet)
    label_font = font(20)
    hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
    for index, frame in enumerate(frames):
        left = (index % columns) * tile_width
        top = (index // columns) * tile_height
        duplicate = next((prior for prior in range(index) if hashes[prior] == hashes[index]), None)
        suffix = f" = f{duplicate:02d}" if duplicate is not None else " unique"
        draw.text((left + 8, top + 8), f"sleeveSettle f{index:02d}{suffix}", font=label_font, fill=(245, 243, 248))
        canvas = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
        canvas.alpha_composite(frame)
        sheet.paste(
            canvas.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST),
            (left, top + label_height),
        )
    return sheet


def build_difference_review(master: Image.Image, poses: list[tuple[str, Image.Image]]) -> Image.Image:
    crop_box = (28, 78, 164, 198)
    scale = 5
    label_height = 42
    width = (crop_box[2] - crop_box[0]) * scale
    height = label_height + (crop_box[3] - crop_box[1]) * scale
    board = Image.new("RGB", (len(poses) * width, height), (20, 19, 24))
    draw = ImageDraw.Draw(board)
    label_font = font(20)
    master_array = np.asarray(master, dtype=np.int16)
    for column, (label, frame) in enumerate(poses):
        frame_array = np.asarray(frame, dtype=np.int16)
        delta = np.max(np.abs(frame_array - master_array), axis=2)
        heat = np.zeros((CELL[1], CELL[0], 4), dtype=np.uint8)
        heat[..., 0] = np.clip(delta * 3, 0, 255).astype(np.uint8)
        heat[..., 1] = np.clip(delta * 0.7, 0, 255).astype(np.uint8)
        heat[..., 2] = np.clip(delta * 2, 0, 255).astype(np.uint8)
        heat[..., 3] = (delta > 0).astype(np.uint8) * 255
        heat_image = Image.fromarray(heat, "RGBA")
        canvas = Image.new("RGBA", CELL, (32, 31, 37, 255))
        canvas.alpha_composite(heat_image)
        crop = canvas.crop(crop_box).convert("RGB").resize(
            ((crop_box[2] - crop_box[0]) * scale, (crop_box[3] - crop_box[1]) * scale),
            Image.Resampling.NEAREST,
        )
        left = column * width
        draw.text((left + 8, 8), label, font=label_font, fill=(245, 243, 248))
        board.paste(crop, (left, label_height))
    return board


def measure_outward_outline_shift(master: Image.Image, frame: Image.Image) -> dict[str, object]:
    """Measure visible sleeve-edge travel below the hair/shoulder overlap."""

    baseline = np.asarray(master.getchannel("A"), dtype=np.uint8)
    candidate = np.asarray(frame.getchannel("A"), dtype=np.uint8)
    left_shifts: list[int] = []
    right_shifts: list[int] = []
    for y in range(112, 190):
        left_base = np.flatnonzero(baseline[y, :96] >= 96)
        left_new = np.flatnonzero(candidate[y, :96] >= 96)
        right_base = np.flatnonzero(baseline[y, 96:] >= 96) + 96
        right_new = np.flatnonzero(candidate[y, 96:] >= 96) + 96
        if left_base.size and left_new.size and left_base.min() != left_new.min():
            left_shifts.append(int(left_base.min() - left_new.min()))
        if right_base.size and right_new.size and right_base.max() != right_new.max():
            right_shifts.append(int(right_new.max() - right_base.max()))

    def summarize(values: list[int]) -> dict[str, object]:
        return {
            "maxPixels": max(values, default=0),
            "medianChangedPixels": float(np.median(values)) if values else 0.0,
            "rowsChanged": len(values),
        }

    return {"left": summarize(left_shifts), "right": summarize(right_shifts)}


def main() -> None:
    master = Image.open(MASTER).convert("RGBA")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    DONORS.mkdir(parents=True, exist_ok=True)
    small_sway = self_warp_sleeves(master, 2.5)
    maximum_sway = self_warp_sleeves(master, 5.0)
    small_sway.save(DONORS / "v4a-self-warp-small.png", optimize=True)
    maximum_sway.save(DONORS / "v4a-self-warp-maximum.png", optimize=True)
    frames = [master, small_sway, maximum_sway, maximum_sway, small_sway, small_sway, master, master, master, master]
    allowed = allowed_change_mask(master)
    outside_counts = [changed_outside_allowed(master, frame, allowed) for frame in frames]
    if any(outside_counts):
        raise ValueError(f"sleeveSettle changed pixels outside the allowed sleeve areas: {outside_counts}")
    if frames[0].tobytes() != frames[-1].tobytes():
        raise ValueError("sleeveSettle entry and exit do not match")

    FRAME_ROOT.mkdir(parents=True, exist_ok=True)
    for index, frame in enumerate(frames):
        frame.save(FRAME_ROOT / f"{index:02d}.png", optimize=True)
    frames[0].save(
        OUTPUT / "sleeve-settle-animation-v3.webp",
        save_all=True,
        append_images=frames[1:],
        duration=DURATIONS,
        loop=0,
        lossless=True,
        method=6,
    )
    build_review(frames, dark=False).save(OUTPUT / "ziling-sleeve-settle-light-review-v3.jpg", quality=98, subsampling=0)
    build_review(frames, dark=True).save(OUTPUT / "ziling-sleeve-settle-edge-review-v3.png", optimize=True)
    build_difference_review(master, [("small 2.5px", small_sway), ("maximum 5px", maximum_sway)]).save(
        OUTPUT / "ziling-sleeve-settle-difference-review-v3.png",
        optimize=True,
    )

    hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
    report = {
        "source": str(SOURCE.relative_to(ROOT)),
        "finalMotionSource": str(MASTER.relative_to(ROOT)),
        "finalMethod": "nonlinear self-warp of v4a sleeve pixels with protected hair, body, hands and shoes",
        "sourceGrid": {"columns": 3, "rows": 1},
        "acceptedDonors": [],
        "rejectedGeneratedDonors": {
            "0": "chroma edge remained visible on light background",
            "1": "chroma edge remained visible on light background",
            "2": "broken outer trim after local compositing"
        },
        "selfWarpAmplitudesPixels": [2.5, 5.0],
        "measuredOutwardOutlineShift": {
            "small": measure_outward_outline_shift(master, small_sway),
            "maximum": measure_outward_outline_shift(master, maximum_sway),
        },
        "frameCount": len(frames),
        "uniquePixelFrames": len(set(hashes)),
        "durationsMs": DURATIONS,
        "durationMs": sum(DURATIONS),
        "entryExitExactMatch": frames[0].tobytes() == frames[-1].tobytes(),
        "allChangesInsideSleeveAreas": not any(outside_counts),
        "changedPixelsOutsideSleeveAreas": outside_counts,
        "frames": [
            {
                "frame": index,
                "sha256": digest,
                "alphaBox": frames[index].getchannel("A").getbbox(),
                "cornerAlpha": [
                    frames[index].getpixel(point)[3]
                    for point in ((0, 0), (191, 0), (0, 207), (191, 207))
                ],
            }
            for index, digest in enumerate(hashes)
        ],
    }
    (OUTPUT / "sleeve-settle-audit-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "frameCount": report["frameCount"],
                "uniquePixelFrames": report["uniquePixelFrames"],
                "durationMs": report["durationMs"],
                "entryExitExactMatch": report["entryExitExactMatch"],
                "allChangesInsideSleeveAreas": report["allChangesInsideSleeveAreas"],
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
