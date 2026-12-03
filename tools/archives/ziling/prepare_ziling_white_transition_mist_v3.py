from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "white-state-v3"
SOURCE = STATE / "sources" / "ziling-white-transition-mist-alpha-v3.png"
OUTPUT = STATE / "transition-mist"
CELL = (192, 208)
LABELS = ("sparse", "spiral", "curtain")
MAX_SIZE = ((132, 196), (152, 198), (160, 200))


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def fit_panel(panel: Image.Image, max_size: tuple[int, int]) -> tuple[Image.Image, tuple[int, int, int, int]]:
    source_box = panel.getchannel("A").getbbox()
    if source_box is None:
        raise ValueError("empty transition mist panel")
    subject = panel.crop(source_box)
    ratio = min(max_size[0] / subject.width, max_size[1] / subject.height)
    size = (max(1, round(subject.width * ratio)), max(1, round(subject.height * ratio)))
    subject = subject.resize(size, Image.Resampling.LANCZOS)
    frame = Image.new("RGBA", CELL, (0, 0, 0, 0))
    x = (CELL[0] - size[0]) // 2
    y = CELL[1] - 4 - size[1]
    frame.alpha_composite(subject, (x, y))
    return frame, source_box


def checker() -> Image.Image:
    result = Image.new("RGBA", CELL, (39, 38, 44, 255))
    draw = ImageDraw.Draw(result)
    for y in range(0, CELL[1], 8):
        for x in range(0, CELL[0], 8):
            if (x // 8 + y // 8) % 2:
                draw.rectangle((x, y, x + 7, y + 7), fill=(81, 79, 87, 255))
    return result


def review(frames: list[Image.Image], dark: bool) -> Image.Image:
    scale = 5
    label_height = 38
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    board = Image.new("RGB", (len(frames) * tile_width, tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    for index, (label, frame) in enumerate(zip(LABELS, frames)):
        left = index * tile_width
        draw.text((left + 8, 7), label, font=font(18), fill=(245, 243, 248))
        bg = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
        bg.alpha_composite(frame)
        board.paste(bg.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST), (left, label_height))
    return board


def main() -> None:
    source = Image.open(SOURCE).convert("RGBA")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    frames: list[Image.Image] = []
    source_boxes: list[tuple[int, int, int, int]] = []
    records: list[dict[str, object]] = []
    for index, (label, max_size) in enumerate(zip(LABELS, MAX_SIZE)):
        left = index * source.width // 3
        right = (index + 1) * source.width // 3
        panel = source.crop((left, 0, right, source.height))
        frame, source_box = fit_panel(panel, max_size)
        frame.save(OUTPUT / f"{index:02d}-{label}.png", optimize=True)
        frames.append(frame)
        source_boxes.append(source_box)
        data = np.asarray(frame, dtype=np.uint8)
        alpha = data[..., 3]
        visible = alpha > 8
        green_dominance = data[..., 1].astype(np.int16) - np.maximum(data[..., 0], data[..., 2]).astype(np.int16)
        records.append({
            "label": label,
            "alphaBox": frame.getchannel("A").getbbox(),
            "opaquePixels": int(np.count_nonzero(alpha >= 245)),
            "partialPixels": int(np.count_nonzero((alpha > 0) & (alpha < 245))),
            "visibleGreenDominanceOver20": int(np.count_nonzero(visible & (green_dominance > 20))),
        })
    review(frames, False).save(OUTPUT / "ziling-white-transition-mist-light-review-v3.jpg", quality=98, subsampling=0)
    review(frames, True).save(OUTPUT / "ziling-white-transition-mist-edge-review-v3.png", optimize=True)
    report = {"sourceBoxes": source_boxes, "effects": records}
    (OUTPUT / "ziling-white-transition-mist-audit-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
