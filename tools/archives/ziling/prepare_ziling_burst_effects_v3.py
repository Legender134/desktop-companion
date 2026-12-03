from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
GATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "quality-gate-v3"
SOURCE = GATE / "sources" / "burst-right-effect-source-green-v3.png"
OUTPUT = GATE / "burst-effects-v3"
CELL = (192, 208)


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def chroma_to_rgba(image: Image.Image) -> Image.Image:
    rgba = np.asarray(image.convert("RGBA"), dtype=np.uint8).copy()
    rgb = rgba[..., :3].astype(np.float32)
    dominance = rgb[..., 1] - np.maximum(rgb[..., 0], rgb[..., 2])
    alpha = np.clip((148.0 - dominance) / 118.0 * 255.0, 0.0, 255.0)
    alpha[dominance >= 148.0] = 0.0
    alpha[dominance <= 30.0] = 255.0
    rgba[..., 3] = np.rint(alpha).astype(np.uint8)
    edge = (rgba[..., 3] > 0) & (rgba[..., 3] < 255)
    maximum_rb = np.maximum(rgba[..., 0], rgba[..., 2])
    rgba[..., 1][edge] = np.minimum(rgba[..., 1][edge], maximum_rb[edge])
    rgba[rgba[..., 3] == 0, :3] = 0
    return Image.fromarray(rgba, "RGBA")


def normalize(image: Image.Image, max_size: tuple[int, int] = (174, 156)) -> Image.Image:
    bbox = image.getchannel("A").getbbox()
    if bbox is None:
        raise ValueError("empty effect donor")
    subject = image.crop(bbox)
    scale = min(max_size[0] / subject.width, max_size[1] / subject.height)
    resized = subject.resize(
        (max(1, round(subject.width * scale)), max(1, round(subject.height * scale))),
        Image.Resampling.LANCZOS,
    )
    result = Image.new("RGBA", CELL, (0, 0, 0, 0))
    result.alpha_composite(resized, ((CELL[0] - resized.width) // 2, (CELL[1] - resized.height) // 2))
    return result


def remove_detached_grid_fragments(image: Image.Image) -> Image.Image:
    """Drop pieces borrowed from a neighbouring grid cell during equal splitting."""

    rgba = np.asarray(image.convert("RGBA"), dtype=np.uint8).copy()
    binary = (rgba[..., 3] > 12).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(binary, 8)
    if count <= 2:
        return image
    main = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    main_mask = (labels == main).astype(np.uint8)
    near_main = cv2.dilate(main_mask, np.ones((25, 25), dtype=np.uint8), iterations=1).astype(bool)
    keep = labels == main
    for component in range(1, count):
        if component == main:
            continue
        component_mask = labels == component
        if np.any(component_mask & near_main):
            keep |= component_mask
    rgba[~keep] = 0
    return Image.fromarray(rgba, "RGBA")


def checker() -> Image.Image:
    result = Image.new("RGBA", CELL, (36, 35, 40, 255))
    draw = ImageDraw.Draw(result)
    for y in range(0, CELL[1], 8):
        for x in range(0, CELL[0], 8):
            color = (36, 35, 40, 255) if (x // 8 + y // 8) % 2 == 0 else (79, 77, 85, 255)
            draw.rectangle((x, y, x + 7, y + 7), fill=color)
    return result


def main() -> None:
    sheet = Image.open(SOURCE).convert("RGBA")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    right: list[Image.Image] = []
    source_boxes = []
    for index in range(3):
        left = index * sheet.width // 3
        right_edge = (index + 1) * sheet.width // 3
        keyed = chroma_to_rgba(sheet.crop((left, 0, right_edge, sheet.height)))
        keyed = remove_detached_grid_fragments(keyed)
        source_box = keyed.getchannel("A").getbbox()
        if source_box is None:
            raise ValueError(f"empty effect {index}")
        source_boxes.append(source_box)
        frame = normalize(keyed)
        frame.save(OUTPUT / f"right-{index:02d}.png", optimize=True)
        frame.transpose(Image.Transpose.FLIP_LEFT_RIGHT).save(OUTPUT / f"left-{index:02d}.png", optimize=True)
        right.append(frame)

    scale = 5
    label_height = 34
    board = Image.new("RGB", (3 * CELL[0] * scale, 2 * (label_height + CELL[1] * scale)), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    label_font = font(18)
    for row, direction in enumerate(("right", "left")):
        for index in range(3):
            frame = Image.open(OUTPUT / f"{direction}-{index:02d}.png").convert("RGBA")
            left = index * CELL[0] * scale
            top = row * (label_height + CELL[1] * scale)
            draw.text((left + 8, top + 7), f"{direction} effect {index}", font=label_font, fill=(245, 243, 248))
            canvas = checker()
            canvas.alpha_composite(frame)
            board.paste(
                canvas.convert("RGB").resize((CELL[0] * scale, CELL[1] * scale), Image.Resampling.NEAREST),
                (left, top + label_height),
            )
    board.save(OUTPUT / "ziling-burst-effect-runtime-review-v3.png", optimize=True)
    report = {
        "source": str(SOURCE.relative_to(ROOT)),
        "sourceGrid": {"columns": 3, "rows": 1},
        "sourceBoxes": source_boxes,
        "normalizedMaxSize": [174, 156],
        "leftMethod": "exact horizontal mirror of approved right effect",
    }
    (OUTPUT / "burst-effect-preparation-report-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
