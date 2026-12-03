from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
STATE = ASSET / "lantern-state-v3"
SOURCE = STATE / "sources" / "ziling-lantern-boundary-alpha-v3c.png"
OUTPUT = STATE / "boundary"
CELL = (192, 208)
TARGET_HEIGHT = 198
FOOTLINE = 202


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def normalize(source: Image.Image) -> Image.Image:
    box = source.getchannel("A").getbbox()
    if box is None:
        raise ValueError("lantern boundary source is empty")
    subject = source.crop(box)
    scale = TARGET_HEIGHT / subject.height
    width = round(subject.width * scale)
    subject = subject.resize((width, TARGET_HEIGHT), Image.Resampling.LANCZOS)
    frame = Image.new("RGBA", CELL, (0, 0, 0, 0))
    frame.alpha_composite(subject, ((CELL[0] - width) // 2, FOOTLINE - TARGET_HEIGHT))
    return frame


def checker() -> Image.Image:
    result = Image.new("RGBA", CELL, (40, 39, 45, 255))
    draw = ImageDraw.Draw(result)
    for y in range(0, CELL[1], 8):
        for x in range(0, CELL[0], 8):
            if (x // 8 + y // 8) % 2:
                draw.rectangle((x, y, x + 7, y + 7), fill=(81, 79, 87, 255))
    return result


def composite(frame: Image.Image, dark: bool) -> Image.Image:
    background = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
    background.alpha_composite(frame)
    return background


def build_full_review(items: list[tuple[str, Image.Image]], dark: bool) -> Image.Image:
    scale = 4
    label_height = 42
    tile_width = CELL[0] * scale
    board = Image.new("RGB", (len(items) * tile_width, label_height + CELL[1] * scale), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    for index, (label, frame) in enumerate(items):
        left = index * tile_width
        draw.text((left + 8, 8), label, font=font(18), fill=(245, 243, 248))
        board.paste(composite(frame, dark).convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST), (left, label_height))
    return board


def build_detail_review(frame: Image.Image) -> Image.Image:
    details = [
        ("face / veil / crown", (52, 2, 141, 83)),
        ("feather mantle / hands / pendant", (45, 64, 148, 145)),
        ("slim hem / shoes", (48, 128, 144, 204)),
    ]
    width = 540
    label_height = 40
    height = 440
    board = Image.new("RGB", (len(details) * width, label_height + height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    rendered = composite(frame, False)
    for index, (label, box) in enumerate(details):
        left = index * width
        draw.text((left + 8, 8), label, font=font(18), fill=(245, 243, 248))
        crop = rendered.crop(box)
        scale = min(width // crop.width, height // crop.height)
        crop = crop.resize((crop.width * scale, crop.height * scale), Image.Resampling.NEAREST)
        board.paste(crop.convert("RGB"), (left + (width - crop.width) // 2, label_height + (height - crop.height) // 2))
    return board


def edge_stats(frame: Image.Image) -> dict[str, int]:
    data = np.asarray(frame, dtype=np.uint8)
    rgb = data[..., :3].astype(np.int16)
    alpha = data[..., 3]
    edge = (alpha > 8) & (alpha < 245)
    dominance = rgb[..., 1] - np.maximum(rgb[..., 0], rgb[..., 2])
    return {
        "partialPixels": int(((alpha > 0) & (alpha < 255)).sum()),
        "edgePixels": int(edge.sum()),
        "greenDominanceGt12": int((edge & (dominance > 12)).sum()),
        "greenDominanceGt24": int((edge & (dominance > 24)).sum()),
    }


def main() -> None:
    source = Image.open(SOURCE).convert("RGBA")
    boundary = normalize(source)
    regular = Image.open(ASSET / "identity-master-v4" / "ziling-main-neutral-192x208-v4a.png").convert("RGBA")
    white = Image.open(ASSET / "white-state-v3" / "boundary" / "ziling-white-seated-boundary-192x208-v3.png").convert("RGBA")
    old = Image.open(ASSET / "lantern-state-v1" / "ziling-lantern-boundary-192x208-v1.png").convert("RGBA")
    nangongwan = Image.open(ASSET / "identity-master-v4" / "nangongwan-gesture-quality-reference.png").convert("RGBA")

    OUTPUT.mkdir(parents=True, exist_ok=True)
    boundary.save(OUTPUT / "ziling-lantern-boundary-192x208-v3.png", optimize=True)
    items = [
        ("紫灵常态身份", regular),
        ("花灯边界 v3 候选", boundary),
        ("白衣状态 v3", white),
        ("旧花灯（判废）", old),
        ("南宫婉质量参照", nangongwan),
    ]
    build_full_review(items, False).save(OUTPUT / "ziling-lantern-boundary-v3-light-review.jpg", quality=98, subsampling=0)
    build_full_review(items, True).save(OUTPUT / "ziling-lantern-boundary-v3-edge-review.png", optimize=True)
    build_detail_review(boundary).save(OUTPUT / "ziling-lantern-boundary-v3-detail-review.png", optimize=True)
    audit = {
        "source": str(SOURCE.relative_to(ROOT)),
        "sourceAlphaBox": source.getchannel("A").getbbox(),
        "targetHeight": TARGET_HEIGHT,
        "footline": FOOTLINE,
        "runtimeAlphaBox": boundary.getchannel("A").getbbox(),
        "cornerAlpha": [boundary.getpixel(point)[3] for point in ((0, 0), (191, 0), (0, 207), (191, 207))],
        "edgeStats": edge_stats(boundary),
    }
    (OUTPUT / "ziling-lantern-boundary-v3-audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(audit, ensure_ascii=False))


if __name__ == "__main__":
    main()
