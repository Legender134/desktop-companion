from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "lantern-state-v3"
SOURCE = STATE / "sources" / "ziling-lantern-turn-alpha-v3.png"
ACTOR_PATH = STATE / "boundary" / "ziling-lantern-boundary-192x208-v3.png"
OUTPUT = STATE / "turn-donors"
CELL = (192, 208)
LABELS = ("quarter-right", "half-right", "farewell-right")


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def normalize(
    panel: Image.Image,
    target_box: tuple[int, int, int, int],
) -> tuple[Image.Image, tuple[int, int, int, int], tuple[int, int, int, int]]:
    source_box = panel.getchannel("A").getbbox()
    if source_box is None:
        raise ValueError("empty turn donor")
    subject = panel.crop(source_box)
    target_height = target_box[3] - target_box[1]
    scale = target_height / subject.height
    width = max(1, round(subject.width * scale))
    subject = subject.resize((width, target_height), Image.Resampling.LANCZOS)
    x = round((target_box[0] + target_box[2] - width) / 2)
    y = target_box[1]
    frame = Image.new("RGBA", CELL, (0, 0, 0, 0))
    frame.alpha_composite(subject, (x, y))
    normalized_box = frame.getchannel("A").getbbox()
    if normalized_box is None:
        raise ValueError("empty normalized turn donor")
    if normalized_box[0] <= 0 or normalized_box[2] >= CELL[0] or normalized_box[1] <= 0 or normalized_box[3] >= CELL[1]:
        raise ValueError(f"turn donor touches runtime edge: {normalized_box}")
    return frame, source_box, normalized_box


def composite(frame: Image.Image, dark: bool = False) -> Image.Image:
    color = (45, 43, 50, 255) if dark else (230, 229, 234, 255)
    canvas = Image.new("RGBA", CELL, color)
    canvas.alpha_composite(frame)
    return canvas.convert("RGB")


def review(items: list[tuple[str, Image.Image]], dark: bool) -> Image.Image:
    scale = 4
    label_height = 42
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    board = Image.new("RGB", (len(items) * tile_width, tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    for index, (label, frame) in enumerate(items):
        left = index * tile_width
        draw.text((left + 8, 9), label, font=font(18), fill=(245, 243, 248))
        board.paste(
            composite(frame, dark).resize((CELL[0] * scale, CELL[1] * scale), Image.Resampling.NEAREST),
            (left, label_height),
        )
    return board


def main() -> None:
    source = Image.open(SOURCE).convert("RGBA")
    actor = Image.open(ACTOR_PATH).convert("RGBA")
    target_box = actor.getchannel("A").getbbox()
    if target_box is None:
        raise ValueError("empty lantern actor boundary")
    OUTPUT.mkdir(parents=True, exist_ok=True)

    donors: list[Image.Image] = []
    records: list[dict[str, object]] = []
    for index, label in enumerate(LABELS):
        left = index * source.width // len(LABELS)
        right = (index + 1) * source.width // len(LABELS)
        panel = source.crop((left, 0, right, source.height))
        donor, source_box, normalized_box = normalize(panel, target_box)
        donor.save(OUTPUT / f"{index:02d}-{label}-normalized.png", optimize=True)
        donors.append(donor)
        records.append(
            {
                "label": label,
                "sourcePanel": [left, 0, right, source.height],
                "sourceBox": source_box,
                "normalizedBox": normalized_box,
            }
        )

    items = [("locked front", actor), *zip(LABELS, donors)]
    review(items, False).save(OUTPUT / "ziling-lantern-turn-donor-light-review-v3.jpg", quality=98, subsampling=0)
    review(items, True).save(OUTPUT / "ziling-lantern-turn-donor-edge-review-v3.png", optimize=True)
    report = {"targetBox": target_box, "donors": records}
    (OUTPUT / "ziling-lantern-turn-donor-report-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
