from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "white-state-v3"
SOURCE = STATE / "sources" / "ziling-white-pendant-gesture-right-alpha-v3.png"
BOUNDARY_PATH = STATE / "boundary" / "ziling-white-seated-boundary-192x208-v3.png"
OUTPUT = STATE / "pendant-donors"
CELL = (192, 208)
LABELS = ("chest", "approach", "touch")


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def normalize_to_box(image: Image.Image, box: tuple[int, int, int, int]) -> Image.Image:
    source_box = image.getchannel("A").getbbox()
    if source_box is None:
        raise ValueError("empty white pendant donor panel")
    subject = image.crop(source_box).resize((box[2] - box[0], box[3] - box[1]), Image.Resampling.LANCZOS)
    frame = Image.new("RGBA", CELL, (0, 0, 0, 0))
    frame.alpha_composite(subject, (box[0], box[1]))
    return frame


def composite(frame: Image.Image) -> Image.Image:
    canvas = Image.new("RGBA", CELL, (230, 229, 234, 255))
    canvas.alpha_composite(frame)
    return canvas.convert("RGB")


def main() -> None:
    source = Image.open(SOURCE).convert("RGBA")
    boundary = Image.open(BOUNDARY_PATH).convert("RGBA")
    boundary_box = boundary.getchannel("A").getbbox()
    if boundary_box is None:
        raise ValueError("empty white boundary")
    OUTPUT.mkdir(parents=True, exist_ok=True)

    normalized: list[Image.Image] = []
    source_boxes: list[tuple[int, int, int, int]] = []
    for index, label in enumerate(LABELS):
        left = index * source.width // 3
        right = (index + 1) * source.width // 3
        panel = source.crop((left, 0, right, source.height))
        source_box = panel.getchannel("A").getbbox()
        if source_box is None:
            raise ValueError(f"empty donor panel {index}")
        source_boxes.append(source_box)
        panel.save(OUTPUT / f"{index:02d}-{label}-raw.png", optimize=True)
        frame = normalize_to_box(panel, boundary_box)
        frame.save(OUTPUT / f"{index:02d}-{label}-normalized.png", optimize=True)
        normalized.append(frame)

    items = [("locked boundary", boundary), *zip(LABELS, normalized)]
    crop_box = (62, 53, 139, 144)
    scale = 6
    label_height = 36
    tile_width = (crop_box[2] - crop_box[0]) * scale
    tile_height = label_height + (crop_box[3] - crop_box[1]) * scale
    board = Image.new("RGB", (len(items) * tile_width, tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    for index, (label, frame) in enumerate(items):
        left = index * tile_width
        draw.text((left + 8, 7), label, font=font(18), fill=(245, 243, 248))
        crop = composite(frame).crop(crop_box).resize(
            ((crop_box[2] - crop_box[0]) * scale, (crop_box[3] - crop_box[1]) * scale),
            Image.Resampling.NEAREST,
        )
        board.paste(crop, (left, label_height))
    board.save(OUTPUT / "ziling-white-pendant-donor-alignment-v3.png", optimize=True)

    full_scale = 3
    full = Image.new("RGB", (len(items) * CELL[0] * full_scale, CELL[1] * full_scale + 36), (22, 21, 26))
    full_draw = ImageDraw.Draw(full)
    for index, (label, frame) in enumerate(items):
        left = index * CELL[0] * full_scale
        full_draw.text((left + 8, 7), label, font=font(18), fill=(245, 243, 248))
        full.paste(
            composite(frame).resize((CELL[0] * full_scale, CELL[1] * full_scale), Image.Resampling.NEAREST),
            (left, 36),
        )
    full.save(OUTPUT / "ziling-white-pendant-donor-fullbody-v3.jpg", quality=98, subsampling=0)

    report = {
        "source": str(SOURCE.relative_to(ROOT)),
        "sourceGrid": {"columns": 3, "rows": 1},
        "labels": list(LABELS),
        "boundaryBox": boundary_box,
        "sourceBoxes": source_boxes,
    }
    (OUTPUT / "white-pendant-donor-report-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
