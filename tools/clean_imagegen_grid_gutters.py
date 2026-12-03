from __future__ import annotations

import argparse
from collections import deque
from pathlib import Path

from PIL import Image


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    return parser.parse_args()


def is_neutral_gutter(pixel: tuple[int, int, int, int]) -> bool:
    red, green, blue, _ = pixel
    return min(red, green, blue) >= 230 and max(red, green, blue) - min(red, green, blue) <= 20


def choose_green_key(image: Image.Image) -> tuple[int, int, int, int]:
    candidates: list[tuple[int, int, int, int]] = []
    for y_fraction in (0.08, 0.16, 0.24):
        for x_fraction in (0.08, 0.16, 0.24):
            pixel = image.getpixel((round(image.width * x_fraction), round(image.height * y_fraction)))
            red, green, blue, alpha = pixel
            if green > red * 1.8 and green > blue * 1.8:
                candidates.append(pixel)
    if not candidates:
        raise ValueError("could not sample the green cell background")
    return tuple(sum(pixel[channel] for pixel in candidates) // len(candidates) for channel in range(4))


def replace_expected_grid_gutters(
    image: Image.Image,
    key: tuple[int, int, int, int],
    *,
    rows: int = 2,
    columns: int = 4,
    half_width: int = 4,
) -> int:
    """Remove thin neutral dividers that do not touch the image border.

    Image generators commonly draw one-pixel white rules exactly on the cell
    boundaries.  A border flood fill cannot reach those rules when green pixels
    surround them, so explicitly clean a narrow band around the expected grid
    axes.  Characters are centered in each cell and never overlap these bands.
    """

    pixels = image.load()
    replaced = 0

    for column in range(1, columns):
        center = round(image.width * column / columns)
        for x in range(max(0, center - half_width), min(image.width, center + half_width + 1)):
            for y in range(image.height):
                if pixels[x, y] != key:
                    pixels[x, y] = key
                    replaced += 1

    for row in range(1, rows):
        center = round(image.height * row / rows)
        for y in range(max(0, center - half_width), min(image.height, center + half_width + 1)):
            for x in range(image.width):
                if pixels[x, y] != key:
                    pixels[x, y] = key
                    replaced += 1

    return replaced


def main() -> None:
    args = parse_args()
    with Image.open(args.input) as source:
        image = source.convert("RGBA")
    key = choose_green_key(image)
    pixels = image.load()
    visited = bytearray(image.width * image.height)
    queue: deque[tuple[int, int]] = deque()

    def add(x: int, y: int) -> None:
        index = y * image.width + x
        if visited[index] or not is_neutral_gutter(pixels[x, y]):
            return
        visited[index] = 1
        queue.append((x, y))

    for x in range(image.width):
        add(x, 0)
        add(x, image.height - 1)
    for y in range(image.height):
        add(0, y)
        add(image.width - 1, y)

    replaced = 0
    while queue:
        x, y = queue.popleft()
        pixels[x, y] = key
        replaced += 1
        if x > 0:
            add(x - 1, y)
        if x + 1 < image.width:
            add(x + 1, y)
        if y > 0:
            add(x, y - 1)
        if y + 1 < image.height:
            add(x, y + 1)

    replaced += replace_expected_grid_gutters(image, key)

    divisible_width = image.width - (image.width % 4)
    divisible_height = image.height - (image.height % 2)
    if (divisible_width, divisible_height) != image.size:
        image = image.crop((0, 0, divisible_width, divisible_height))

    args.output.parent.mkdir(parents=True, exist_ok=True)
    image.save(args.output)
    print({"key": key, "replacedPixels": replaced, "output": str(args.output)})


if __name__ == "__main__":
    main()
