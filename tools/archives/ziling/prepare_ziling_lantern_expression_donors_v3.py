from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "lantern-state-v3"
SOURCE = STATE / "sources" / "ziling-lantern-expression-alpha-v3.png"
ACTOR_PATH = STATE / "boundary" / "ziling-lantern-boundary-192x208-v3.png"
OUTPUT = STATE / "expression-donors"
CELL = (192, 208)
LABELS = ("neutral", "soft-smile", "downcast", "closed")


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def normalize(panel: Image.Image, target_box: tuple[int, int, int, int]) -> tuple[Image.Image, tuple[int, int, int, int]]:
    source_box = panel.getchannel("A").getbbox()
    if source_box is None:
        raise ValueError("empty expression donor")
    subject = panel.crop(source_box).resize((target_box[2] - target_box[0], target_box[3] - target_box[1]), Image.Resampling.LANCZOS)
    frame = Image.new("RGBA", CELL, (0, 0, 0, 0))
    frame.alpha_composite(subject, (target_box[0], target_box[1]))
    return frame, source_box


def composite(frame: Image.Image) -> Image.Image:
    canvas = Image.new("RGBA", CELL, (230, 229, 234, 255))
    canvas.alpha_composite(frame)
    return canvas.convert("RGB")


def main() -> None:
    source = Image.open(SOURCE).convert("RGBA")
    actor = Image.open(ACTOR_PATH).convert("RGBA")
    target_box = actor.getchannel("A").getbbox()
    if target_box is None:
        raise ValueError("empty lantern actor boundary")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    donors: list[Image.Image] = []
    source_boxes: list[tuple[int, int, int, int]] = []
    for index, label in enumerate(LABELS):
        left = index * source.width // 4
        right = (index + 1) * source.width // 4
        panel = source.crop((left, 0, right, source.height))
        donor, source_box = normalize(panel, target_box)
        donor.save(OUTPUT / f"{index:02d}-{label}-normalized.png", optimize=True)
        donors.append(donor)
        source_boxes.append(source_box)

    items = [("locked actor", actor), *zip(LABELS, donors)]
    crop_box = (62, 28, 130, 82)
    scale = 12
    label_height = 38
    tile_width = (crop_box[2] - crop_box[0]) * scale
    tile_height = label_height + (crop_box[3] - crop_box[1]) * scale
    board = Image.new("RGB", (len(items) * tile_width, tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    for index, (label, frame) in enumerate(items):
        left = index * tile_width
        draw.text((left + 8, 8), label, font=font(18), fill=(245, 243, 248))
        crop = composite(frame).crop(crop_box).resize(((crop_box[2] - crop_box[0]) * scale, (crop_box[3] - crop_box[1]) * scale), Image.Resampling.NEAREST)
        board.paste(crop, (left, label_height))
    board.save(OUTPUT / "ziling-lantern-expression-face-alignment-v3.png", optimize=True)

    full_scale = 3
    full = Image.new("RGB", (len(items) * CELL[0] * full_scale, CELL[1] * full_scale + 38), (22, 21, 26))
    full_draw = ImageDraw.Draw(full)
    for index, (label, frame) in enumerate(items):
        left = index * CELL[0] * full_scale
        full_draw.text((left + 8, 8), label, font=font(18), fill=(245, 243, 248))
        full.paste(composite(frame).resize((CELL[0] * full_scale, CELL[1] * full_scale), Image.Resampling.NEAREST), (left, 38))
    full.save(OUTPUT / "ziling-lantern-expression-fullbody-v3.jpg", quality=98, subsampling=0)
    report = {"targetBox": target_box, "sourceBoxes": source_boxes, "labels": list(LABELS)}
    (OUTPUT / "ziling-lantern-expression-donor-report-v3.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
