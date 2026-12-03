from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFont


ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "lantern-state-v3"
SOURCE = STATE / "sources" / "ziling-lantern-ambient-alpha-v3.png"
OUTPUT = STATE / "ambient"
CELL = (192, 208)
TARGET_WIDTH = 174
BOTTOM = 204


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def normalize_low_pair(source: Image.Image) -> tuple[Image.Image, tuple[int, int, int, int]]:
    panel = source.crop((0, 0, source.width // 3, source.height))
    box = panel.getchannel("A").getbbox()
    if box is None:
        raise ValueError("empty lantern pair")
    subject = panel.crop(box)
    height = round(subject.height * TARGET_WIDTH / subject.width)
    subject = subject.resize((TARGET_WIDTH, height), Image.Resampling.LANCZOS)
    frame = Image.new("RGBA", CELL, (0, 0, 0, 0))
    frame.alpha_composite(subject, ((CELL[0] - TARGET_WIDTH) // 2, BOTTOM - height))
    return frame, box


def color_variant(base: Image.Image, saturation: float, brightness: float) -> Image.Image:
    alpha = base.getchannel("A")
    rgb = ImageEnhance.Color(base.convert("RGB")).enhance(saturation)
    rgb = ImageEnhance.Brightness(rgb).enhance(brightness)
    result = rgb.convert("RGBA")
    result.putalpha(alpha)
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
    labels = ("locked low", "warm +4%", "shimmer +7%")
    scale = 6
    label_height = 38
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    board = Image.new("RGB", (3 * tile_width, tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    for index, (label, frame) in enumerate(zip(labels, frames)):
        left = index * tile_width
        draw.text((left + 8, 7), label, font=font(18), fill=(245, 243, 248))
        bg = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
        bg.alpha_composite(frame)
        board.paste(bg.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST), (left, label_height))
    return board


def edge_stats(frame: Image.Image) -> dict[str, int]:
    data = np.asarray(frame, dtype=np.uint8)
    rgb = data[..., :3].astype(np.int16)
    alpha = data[..., 3]
    edge = (alpha > 8) & (alpha < 245)
    dominance = rgb[..., 1] - np.maximum(rgb[..., 0], rgb[..., 2])
    return {
        "alphaBox": frame.getchannel("A").getbbox(),
        "partialPixels": int(np.count_nonzero((alpha > 0) & (alpha < 255))),
        "greenDominanceGt12": int(np.count_nonzero(edge & (dominance > 12))),
        "greenDominanceGt24": int(np.count_nonzero(edge & (dominance > 24))),
    }


def main() -> None:
    source = Image.open(SOURCE).convert("RGBA")
    base, source_box = normalize_low_pair(source)
    warm = color_variant(base, 1.02, 1.04)
    shimmer = color_variant(base, 1.04, 1.07)
    frames = [base, warm, shimmer]
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for index, (label, frame) in enumerate(zip(("low", "warm", "shimmer"), frames)):
        frame.save(OUTPUT / f"{index:02d}-{label}.png", optimize=True)
    review(frames, False).save(OUTPUT / "ziling-lantern-ambient-light-review-v3.jpg", quality=98, subsampling=0)
    review(frames, True).save(OUTPUT / "ziling-lantern-ambient-edge-review-v3.png", optimize=True)
    report = {
        "sourcePanel": 0,
        "sourceBox": source_box,
        "targetWidth": TARGET_WIDTH,
        "bottom": BOTTOM,
        "sameAlphaAllVariants": all(frame.getchannel("A").tobytes() == base.getchannel("A").tobytes() for frame in frames),
        "effects": [edge_stats(frame) for frame in frames],
        "rejectedGeneratedPanels": [
            "panel 1: lantern body grows with intensity",
            "panel 2: lantern body and halo grow with intensity",
        ],
    }
    (OUTPUT / "ziling-lantern-ambient-audit-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
