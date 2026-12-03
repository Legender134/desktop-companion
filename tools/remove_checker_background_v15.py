from __future__ import annotations

from collections import deque
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter


ROOT = Path(__file__).resolve().parents[1]
V15 = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "identity-master-v15"
SOURCE = V15 / "ziling-main-neutral-checker-v15.png"
OUTPUT = V15 / "ziling-main-neutral-alpha-v15.png"


def main() -> None:
    image = Image.open(SOURCE).convert("RGB")
    rgb = np.asarray(image, dtype=np.int16)
    height, width = rgb.shape[:2]

    maximum = rgb.max(axis=2)
    minimum = rgb.min(axis=2)
    neutral = (maximum - minimum) <= 10
    pale = minimum >= 226
    candidate = neutral & pale

    outside = np.zeros((height, width), dtype=bool)
    queue: deque[tuple[int, int]] = deque()
    for x in range(width):
        if candidate[0, x]:
            queue.append((0, x))
        if candidate[height - 1, x]:
            queue.append((height - 1, x))
    for y in range(height):
        if candidate[y, 0]:
            queue.append((y, 0))
        if candidate[y, width - 1]:
            queue.append((y, width - 1))

    while queue:
        y, x = queue.popleft()
        if outside[y, x] or not candidate[y, x]:
            continue
        outside[y, x] = True
        if y:
            queue.append((y - 1, x))
        if y + 1 < height:
            queue.append((y + 1, x))
        if x:
            queue.append((y, x - 1))
        if x + 1 < width:
            queue.append((y, x + 1))

    hard_alpha = Image.fromarray((~outside).astype(np.uint8) * 255, "L")
    # A sub-pixel feather keeps hair and sheer-fabric boundaries from stair-stepping.
    alpha = hard_alpha.filter(ImageFilter.GaussianBlur(0.55))
    alpha_array = np.asarray(alpha, dtype=np.uint8).copy()
    alpha_array[outside & (alpha_array < 16)] = 0
    result = image.convert("RGBA")
    result.putalpha(Image.fromarray(alpha_array, "L"))
    result.save(OUTPUT)
    print(f"wrote {OUTPUT}")
    print(f"transparent={int((alpha_array == 0).sum())} partial={int(((alpha_array > 0) & (alpha_array < 255)).sum())}")


if __name__ == "__main__":
    main()
