from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "lantern-state-v3"
ACTOR_PATH = STATE / "boundary" / "ziling-lantern-boundary-192x208-v3.png"
AMBIENT_PATH = STATE / "ambient" / "00-low.png"
OUTPUT = STATE / "state-boundary"
CELL = (192, 208)


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def checker() -> Image.Image:
    result = Image.new("RGBA", CELL, (39, 38, 44, 255))
    draw = ImageDraw.Draw(result)
    for y in range(0, CELL[1], 8):
        for x in range(0, CELL[0], 8):
            if (x // 8 + y // 8) % 2:
                draw.rectangle((x, y, x + 7, y + 7), fill=(81, 79, 87, 255))
    return result


def review(items: list[tuple[str, Image.Image]], dark: bool) -> Image.Image:
    scale = 5
    label_height = 40
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    board = Image.new("RGB", (len(items) * tile_width, tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    for index, (label, frame) in enumerate(items):
        left = index * tile_width
        draw.text((left + 8, 8), label, font=font(18), fill=(245, 243, 248))
        bg = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
        bg.alpha_composite(frame)
        board.paste(bg.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST), (left, label_height))
    return board


def main() -> None:
    actor = Image.open(ACTOR_PATH).convert("RGBA")
    ambient = Image.open(AMBIENT_PATH).convert("RGBA")
    boundary = ambient.copy()
    boundary.alpha_composite(actor)
    corners = ((0, 0), (191, 0), (0, 207), (191, 207))
    if any(boundary.getpixel(point)[3] for point in corners):
        raise ValueError("lantern state boundary touches a canvas corner")

    actor_data = np.asarray(actor, dtype=np.uint8)
    result_data = np.asarray(boundary, dtype=np.uint8)
    opaque_actor = actor_data[..., 3] == 255
    opaque_actor_rgb_differences = int(np.count_nonzero(np.any(actor_data[..., :3] != result_data[..., :3], axis=2) & opaque_actor))
    if opaque_actor_rgb_differences:
        raise ValueError("ambient altered opaque actor pixels")

    OUTPUT.mkdir(parents=True, exist_ok=True)
    boundary.save(OUTPUT / "ziling-lantern-state-boundary-192x208-v3.png", optimize=True)
    items = [("actor only", actor), ("ambient only", ambient), ("locked state boundary", boundary)]
    review(items, False).save(OUTPUT / "ziling-lantern-state-boundary-light-review-v3.jpg", quality=98, subsampling=0)
    review(items, True).save(OUTPUT / "ziling-lantern-state-boundary-edge-review-v3.png", optimize=True)
    audit = {
        "actorAlphaBox": actor.getchannel("A").getbbox(),
        "ambientAlphaBox": ambient.getchannel("A").getbbox(),
        "stateBoundaryAlphaBox": boundary.getchannel("A").getbbox(),
        "cornerAlpha": [boundary.getpixel(point)[3] for point in corners],
        "fullyOpaqueActorRgbDifferences": opaque_actor_rgb_differences,
        "semiTransparentActorRgbDifferences": int(np.count_nonzero(
            np.any(actor_data[..., :3] != result_data[..., :3], axis=2)
            & (actor_data[..., 3] > 0)
            & (actor_data[..., 3] < 255)
        )),
        "layerOrder": ["ambient", "actor"],
    }
    (OUTPUT / "ziling-lantern-state-boundary-audit-v3.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(audit, ensure_ascii=False))


if __name__ == "__main__":
    main()
