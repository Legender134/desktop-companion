from __future__ import annotations

import hashlib
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
GATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "quality-gate-v3"
OUTPUT = GATE / "frame-audit-v4"
CELL = (192, 208)
ACTION_NAMES = ("idle", "moveRight", "moveLeft", "handSalute", "veilTouch", "quietListen", "turnBack")


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def load_frames(action: str, expected: int) -> list[Image.Image]:
    root = GATE / "runtime-frames" / action
    paths = [root / f"{index:02d}.png" for index in range(expected)]
    missing = [str(path) for path in paths if not path.exists()]
    if missing:
        raise FileNotFoundError(f"missing materialized runtime frames: {missing}")
    return [Image.open(path).convert("RGBA") for path in paths]


def sha256(frame: Image.Image) -> str:
    return hashlib.sha256(frame.tobytes()).hexdigest()


def checker(size: tuple[int, int], unit: int = 12) -> Image.Image:
    result = Image.new("RGB", size, (35, 34, 39))
    draw = ImageDraw.Draw(result)
    colors = ((35, 34, 39), (74, 72, 80))
    for y in range(0, size[1], unit):
        for x in range(0, size[0], unit):
            draw.rectangle((x, y, x + unit - 1, y + unit - 1), fill=colors[(x // unit + y // unit) % 2])
    return result


def composite(frame: Image.Image, background: Image.Image | tuple[int, int, int]) -> Image.Image:
    if isinstance(background, tuple):
        canvas = Image.new("RGBA", CELL, (*background, 255))
    else:
        canvas = background.convert("RGBA")
    canvas.alpha_composite(frame)
    return canvas.convert("RGB")


def border_alpha_count(alpha: Image.Image) -> int:
    count = 0
    for x in range(alpha.width):
        count += alpha.getpixel((x, 0)) > 0
        count += alpha.getpixel((x, alpha.height - 1)) > 0
    for y in range(1, alpha.height - 1):
        count += alpha.getpixel((0, y)) > 0
        count += alpha.getpixel((alpha.width - 1, y)) > 0
    return count


def partial_green_pixels(frame: Image.Image) -> int:
    count = 0
    for red, green, blue, alpha in frame.get_flattened_data():
        if 2 < alpha < 253 and green - max(red, blue) >= 28 and green >= 72:
            count += 1
    return count


def build_sheet(action: str, frames: list[Image.Image], *, dark: bool) -> Image.Image:
    columns = 4
    scale = 4 if not dark else 3
    label_height = 42
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    rows = (len(frames) + columns - 1) // columns
    background = (230, 229, 234) if not dark else None
    sheet = Image.new("RGB", (columns * tile_width, rows * tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(sheet)
    label_font = font(20 if not dark else 18)
    hashes = [sha256(frame) for frame in frames]
    for index, frame in enumerate(frames):
        x = (index % columns) * tile_width
        y = (index // columns) * tile_height
        duplicate = next((prior for prior in range(index) if hashes[prior] == hashes[index]), None)
        bbox = frame.getchannel("A").getbbox()
        suffix = f" = f{duplicate:02d}" if duplicate is not None else " unique"
        draw.text((x + 8, y + 8), f"{action} f{index:02d}{suffix}  bbox={bbox}", fill=(245, 243, 248), font=label_font)
        if dark:
            tile = composite(frame, checker(CELL, unit=8))
        else:
            tile = composite(frame, background)
        tile = tile.resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST)
        sheet.paste(tile, (x, y + label_height))
    return sheet


def crop_relative(frame: Image.Image, region: str) -> Image.Image:
    bbox = frame.getchannel("A").getbbox()
    if bbox is None:
        raise ValueError("empty frame")
    left, top, right, bottom = bbox
    width = right - left
    height = bottom - top
    if region == "head":
        box = (
            max(0, round(left - width * 0.05)),
            max(0, top),
            min(CELL[0], round(right + width * 0.05)),
            min(CELL[1], round(top + height * 0.42)),
        )
    elif region == "torso":
        box = (
            max(0, round(left + width * 0.08)),
            max(0, round(top + height * 0.25)),
            min(CELL[0], round(right - width * 0.08)),
            min(CELL[1], round(top + height * 0.68)),
        )
    else:
        raise ValueError(region)
    return frame.crop(box)


def build_detail_sheet(action: str, frames: list[Image.Image], region: str) -> Image.Image:
    hashes = [sha256(frame) for frame in frames]
    unique_indices = [index for index, digest in enumerate(hashes) if digest not in hashes[:index]]
    scale = 8
    label_height = 40
    crops = [(index, crop_relative(frames[index], region)) for index in unique_indices]
    tile_width = max(crop.width for _, crop in crops) * scale
    tile_height = label_height + max(crop.height for _, crop in crops) * scale
    sheet = Image.new("RGB", (len(crops) * tile_width, tile_height), (230, 229, 234))
    draw = ImageDraw.Draw(sheet)
    detail_font = font(20)
    for column, (index, crop) in enumerate(crops):
        x = column * tile_width
        draw.text((x + 8, 8), f"{action} f{index:02d} {region}", fill=(30, 28, 35), font=detail_font)
        crop_canvas = Image.new("RGBA", crop.size, (230, 229, 234, 255))
        crop_canvas.alpha_composite(crop)
        rendered = crop_canvas.convert("RGB").resize(
            (crop.width * scale, crop.height * scale), Image.Resampling.NEAREST
        )
        sheet.paste(rendered, (x + (tile_width - rendered.width) // 2, label_height))
    return sheet


def main() -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    frame_root = OUTPUT / "frames"
    audit: dict[str, object] = {
        "cellSize": list(CELL),
        "scope": "all 58 frames in quality-gate-v3",
        "actions": {},
    }
    global_first_seen: dict[str, str] = {}
    total = 0
    unique = 0
    expected_counts = {
        name: data["frameCount"]
        for name, data in json.loads((GATE / "audit-v3.json").read_text(encoding="utf-8"))["actions"].items()
    }
    for action in ACTION_NAMES:
        frames = load_frames(action, expected_counts[action])
        action_dir = frame_root / action
        action_dir.mkdir(parents=True, exist_ok=True)
        records: list[dict[str, object]] = []
        for index, frame in enumerate(frames):
            digest = sha256(frame)
            key = f"{action}/f{index:02d}"
            duplicate_of = global_first_seen.get(digest)
            if duplicate_of is None:
                global_first_seen[digest] = key
                unique += 1
            alpha = frame.getchannel("A")
            bbox = alpha.getbbox()
            if bbox is None:
                margins = None
            else:
                margins = [bbox[0], bbox[1], CELL[0] - bbox[2], CELL[1] - bbox[3]]
            frame.save(action_dir / f"{index:02d}.png", optimize=True)
            records.append(
                {
                    "frame": index,
                    "sha256": digest,
                    "duplicateOf": duplicate_of,
                    "alphaBox": bbox,
                    "edgeMargins": margins,
                    "borderAlphaPixels": border_alpha_count(alpha),
                    "partiallyTransparentPixels": sum(1 for value in alpha.get_flattened_data() if 0 < value < 255),
                    "possibleGreenSpillPixels": partial_green_pixels(frame),
                }
            )
            total += 1
        audit["actions"][action] = {"frameCount": len(frames), "frames": records}
        build_sheet(action, frames, dark=False).save(OUTPUT / f"{action}-light-audit-v4.jpg", quality=98, subsampling=0)
        build_sheet(action, frames, dark=True).save(OUTPUT / f"{action}-edge-audit-v4.png", optimize=True)
        build_detail_sheet(action, frames, "head").save(OUTPUT / f"{action}-head-detail-v4.png", optimize=True)
        if action not in {"moveRight", "moveLeft"}:
            build_detail_sheet(action, frames, "torso").save(OUTPUT / f"{action}-torso-detail-v4.png", optimize=True)
    audit["totalFrames"] = total
    audit["uniquePixelFrames"] = unique
    audit["exactDuplicateFrames"] = total - unique
    (OUTPUT / "frame-audit-v4.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"totalFrames": total, "uniquePixelFrames": unique, "exactDuplicateFrames": total - unique}, ensure_ascii=False))


if __name__ == "__main__":
    main()
