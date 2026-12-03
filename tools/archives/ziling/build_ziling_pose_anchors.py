from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


POSE_NAMES = (
    "neutral",
    "salute-lift",
    "salute-joined",
    "salute-bow",
    "veil-touch",
    "quiet-listen",
    "turn-back",
    "glide-right",
)


def _occupied_spans(alpha: Image.Image, y0: int, y1: int) -> list[tuple[int, int]]:
    occupied = [
        alpha.crop((x, y0, x + 1, y1)).getbbox() is not None
        for x in range(alpha.width)
    ]
    spans: list[tuple[int, int]] = []
    start: int | None = None
    for x, visible in enumerate((*occupied, False)):
        if visible and start is None:
            start = x
        elif not visible and start is not None:
            spans.append((start, x))
            start = None
    return spans


def _row_bounds(alpha: Image.Image, y0: int, y1: int) -> list[int]:
    spans = _occupied_spans(alpha, y0, y1)
    if len(spans) != 4:
        raise ValueError(f"expected four separated poses, found {len(spans)}")
    return [
        0,
        (spans[0][1] + spans[1][0]) // 2,
        (spans[1][1] + spans[2][0]) // 2,
        (spans[2][1] + spans[3][0]) // 2,
        alpha.width,
    ]


def _trim(image: Image.Image, padding: int = 16) -> Image.Image:
    alpha = image.getchannel("A")
    bbox = alpha.getbbox()
    if bbox is None:
        raise ValueError("pose cell is fully transparent")
    left, top, right, bottom = bbox
    left = max(0, left - padding)
    top = max(0, top - padding)
    right = min(image.width, right + padding)
    bottom = min(image.height, bottom + padding)
    return image.crop((left, top, right, bottom))


def _fit_cell(image: Image.Image, *, flying: bool) -> Image.Image:
    max_width = 184 if not flying else 188
    max_height = 194 if not flying else 184
    scale = min(max_width / image.width, max_height / image.height)
    size = (
        max(1, round(image.width * scale)),
        max(1, round(image.height * scale)),
    )
    resized = image.resize(size, Image.Resampling.LANCZOS)
    cell = Image.new("RGBA", (192, 208), (0, 0, 0, 0))
    x = (192 - resized.width) // 2
    y = (208 - resized.height) // 2 if flying else 202 - resized.height
    cell.alpha_composite(resized, (x, y))
    return cell


def _review(cells: list[Image.Image], output: Path) -> None:
    scale = 3
    label_height = 34
    sheet = Image.new(
        "RGB",
        (4 * 192 * scale, 2 * (208 * scale + label_height)),
        (226, 225, 231),
    )
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=20)
    for index, (name, cell) in enumerate(zip(POSE_NAMES, cells, strict=True)):
        x = (index % 4) * 192 * scale
        y = (index // 4) * (208 * scale + label_height)
        checker = Image.new("RGB", (192 * scale, 208 * scale), (226, 225, 231))
        checker.paste(
            cell.resize((192 * scale, 208 * scale), Image.Resampling.NEAREST),
            mask=cell.getchannel("A").resize(
                (192 * scale, 208 * scale), Image.Resampling.NEAREST
            ),
        )
        sheet.paste(checker, (x, y))
        draw.text((x + 8, y + 208 * scale + 5), name, fill=(35, 30, 42), font=font)
    output.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(output, quality=96, subsampling=0)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Split Zi Ling's 4x2 key-pose sheet into production anchors."
    )
    parser.add_argument("source", type=Path, help="RGBA pose sheet with key removed")
    parser.add_argument("output", type=Path, help="Output directory")
    args = parser.parse_args()

    source = Image.open(args.source).convert("RGBA")
    alpha = source.getchannel("A")
    y_bounds = [0, source.height // 2, source.height]
    x_bounds_by_row = [
        _row_bounds(alpha, y_bounds[row], y_bounds[row + 1]) for row in range(2)
    ]
    anchors_dir = args.output / "anchors-alpha"
    cells_dir = args.output / "cells-192x208"
    anchors_dir.mkdir(parents=True, exist_ok=True)
    cells_dir.mkdir(parents=True, exist_ok=True)

    cells: list[Image.Image] = []
    for index, name in enumerate(POSE_NAMES):
        column = index % 4
        row = index // 4
        x_bounds = x_bounds_by_row[row]
        crop = source.crop(
            (
                x_bounds[column],
                y_bounds[row],
                x_bounds[column + 1],
                y_bounds[row + 1],
            )
        )
        anchor = _trim(crop)
        anchor.save(anchors_dir / f"{index:02d}-{name}.png", optimize=True)
        cell = _fit_cell(anchor, flying=name == "glide-right")
        cell.save(cells_dir / f"{index:02d}-{name}.png", optimize=True)
        cells.append(cell)

    _review(cells, args.output / "ziling-daily-pose-anchors-review-v1.jpg")


if __name__ == "__main__":
    main()
