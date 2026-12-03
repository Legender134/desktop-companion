from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
GATE = ASSET / "quality-gate-v3"
SOURCE = GATE / "sources" / "gaze-source-green-v3.png"
CENTRE_SOURCE = GATE / "sources" / "gaze-centre-source-green-v3.png"
MASTER = ASSET / "identity-master-v4" / "ziling-main-neutral-192x208-v4a.png"
OUTPUT = GATE / "gaze-donors-v3"
CELL = (192, 208)
DIRECTIONS = ("up", "upperRight", "right", "lowerRight", "down", "lowerLeft", "left", "upperLeft")


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def chroma_to_rgba(image: Image.Image) -> Image.Image:
    rgba = np.asarray(image.convert("RGBA"), dtype=np.uint8).copy()
    rgb = rgba[..., :3].astype(np.float32)
    green_dominance = rgb[..., 1] - np.maximum(rgb[..., 0], rgb[..., 2])
    # Image generation produced a vivid but not literal #00ff00 background
    # (typically about 16,244,21). Strongly green pixels are transparent;
    # only the anti-aliased boundary receives a smooth partial alpha.
    alpha = np.clip((155.0 - green_dominance) / 125.0 * 255.0, 0.0, 255.0)
    alpha[green_dominance >= 155.0] = 0.0
    alpha[green_dominance <= 30.0] = 255.0
    rgba[..., 3] = np.rint(alpha).astype(np.uint8)

    # Neutralize chroma spill only on translucent boundary pixels. Opaque
    # authored colours, including gold ornaments, are left untouched.
    edge = (rgba[..., 3] > 0) & (rgba[..., 3] < 255)
    maximum_rb = np.maximum(rgba[..., 0], rgba[..., 2])
    rgba[..., 1][edge] = np.minimum(rgba[..., 1][edge], maximum_rb[edge])
    rgba[rgba[..., 3] == 0, :3] = 0
    return Image.fromarray(rgba, "RGBA")


def trim(image: Image.Image) -> Image.Image:
    bbox = image.getchannel("A").getbbox()
    if bbox is None:
        raise ValueError("empty chroma-keyed donor")
    return image.crop(bbox)


def place_in_bbox(image: Image.Image, box: tuple[int, int, int, int]) -> Image.Image:
    image = trim(image)
    left, top, right, bottom = box
    resized = image.resize((right - left, bottom - top), Image.Resampling.LANCZOS)
    result = Image.new("RGBA", CELL, (0, 0, 0, 0))
    result.alpha_composite(resized, (left, top))
    return result


def composite(image: Image.Image) -> Image.Image:
    canvas = Image.new("RGBA", CELL, (230, 229, 234, 255))
    canvas.alpha_composite(image)
    return canvas.convert("RGB")


def main() -> None:
    sheet = Image.open(SOURCE).convert("RGBA")
    master = Image.open(MASTER).convert("RGBA")
    master_box = master.getchannel("A").getbbox()
    if master_box is None:
        raise ValueError("empty v4a master")

    OUTPUT.mkdir(parents=True, exist_ok=True)
    raw_dir = OUTPUT / "keyed-cells"
    normalized_dir = OUTPUT / "normalized-192x208"
    raw_dir.mkdir(parents=True, exist_ok=True)
    normalized_dir.mkdir(parents=True, exist_ok=True)

    normalized: list[Image.Image] = []
    source_boxes: list[tuple[int, int, int, int]] = []
    for index, direction in enumerate(DIRECTIONS):
        row, column = divmod(index, 4)
        left = column * sheet.width // 4
        right = (column + 1) * sheet.width // 4
        top = row * sheet.height // 2
        bottom = (row + 1) * sheet.height // 2
        keyed = chroma_to_rgba(sheet.crop((left, top, right, bottom)))
        source_box = keyed.getchannel("A").getbbox()
        if source_box is None:
            raise ValueError(f"empty donor {index}")
        source_boxes.append(source_box)
        keyed.save(raw_dir / f"{index:02d}-{direction}.png", optimize=True)
        frame = place_in_bbox(keyed, master_box)
        frame.save(normalized_dir / f"{index:02d}-{direction}.png", optimize=True)
        normalized.append(frame)

    centre_keyed = chroma_to_rgba(Image.open(CENTRE_SOURCE).convert("RGBA"))
    centre_source_box = centre_keyed.getchannel("A").getbbox()
    if centre_source_box is None:
        raise ValueError("empty centre donor")
    centre_keyed.save(raw_dir / "08-centre.png", optimize=True)
    centre_frame = place_in_bbox(centre_keyed, master_box)
    centre_frame.save(normalized_dir / "08-centre.png", optimize=True)

    crop_box = (60, 38, 132, 78)
    scale = 8
    label_height = 34
    crop_size = (crop_box[2] - crop_box[0], crop_box[3] - crop_box[1])
    tile_size = (crop_size[0] * scale, label_height + crop_size[1] * scale)
    board = Image.new("RGB", (4 * tile_size[0], 2 * tile_size[1]), (230, 229, 234))
    draw = ImageDraw.Draw(board)
    label_font = font(18)
    for index, (direction, frame) in enumerate(zip(DIRECTIONS, normalized)):
        row, column = divmod(index, 4)
        x = column * tile_size[0]
        y = row * tile_size[1]
        draw.text((x + 8, y + 6), f"{index}: {direction}", font=label_font, fill=(32, 29, 37))
        crop = composite(frame).crop(crop_box).resize(
            (crop_size[0] * scale, crop_size[1] * scale),
            Image.Resampling.NEAREST,
        )
        board.paste(crop, (x, y + label_height))
    board.save(OUTPUT / "ziling-gaze-donor-head-alignment-v3.png", optimize=True)

    comparison = Image.new("RGB", (3 * CELL[0] * 5, (32 + CELL[1]) * 5), (230, 229, 234))
    comparison_draw = ImageDraw.Draw(comparison)
    comparison_font = font(18 * 5)
    compare_items = (
        ("v4a master", master),
        ("8-way up donor", normalized[0]),
        ("centre donor", centre_frame),
    )
    for index, (label, frame) in enumerate(compare_items):
        left = index * CELL[0] * 5
        comparison_draw.text((left + 30, 20), label, font=comparison_font, fill=(32, 29, 37))
        rendered = composite(frame).resize((CELL[0] * 5, CELL[1] * 5), Image.Resampling.NEAREST)
        comparison.paste(rendered, (left, 32 * 5))
    comparison.save(OUTPUT / "ziling-gaze-centre-runtime-comparison-v3.png", optimize=True)

    report = {
        "source": str(SOURCE.relative_to(ROOT)),
        "sourceGrid": {"columns": 4, "rows": 2},
        "directions": list(DIRECTIONS),
        "masterBox": master_box,
        "sourceBoxes": source_boxes,
        "centreSource": str(CENTRE_SOURCE.relative_to(ROOT)),
        "centreSourceBox": centre_source_box,
        "outputCellSize": list(CELL),
    }
    (OUTPUT / "donor-preparation-report-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
