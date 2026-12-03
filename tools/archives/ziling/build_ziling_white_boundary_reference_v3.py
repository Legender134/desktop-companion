from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
NANGONGWAN = ROOT / "tools" / "archives" / "nangongwan-complete-showcase-v2.4.6"
OUTPUT = ASSET / "white-state-v3" / "boundary-review"
CELL = (192, 208)


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def action_frames(atlas: Image.Image, action: dict[str, object]) -> list[Image.Image]:
    columns = atlas.width // CELL[0]
    start = int(action["row"]) * columns + int(action.get("startColumn", 0))
    frames: list[Image.Image] = []
    for offset in range(int(action["frameCount"])):
        row, column = divmod(start + offset, columns)
        frames.append(
            atlas.crop(
                (column * CELL[0], row * CELL[1], (column + 1) * CELL[0], (row + 1) * CELL[1])
            )
        )
    return frames


def checker() -> Image.Image:
    result = Image.new("RGBA", CELL, (42, 41, 47, 255))
    draw = ImageDraw.Draw(result)
    for y in range(0, CELL[1], 8):
        for x in range(0, CELL[0], 8):
            if (x // 8 + y // 8) % 2:
                draw.rectangle((x, y, x + 7, y + 7), fill=(82, 80, 88, 255))
    return result


def head_crop(frame: Image.Image) -> Image.Image:
    box = frame.getchannel("A").getbbox()
    if box is None:
        raise ValueError("empty frame")
    return frame.crop((max(0, box[0] - 6), max(0, box[1] - 4), min(CELL[0], box[2] + 6), min(CELL[1], box[1] + 92)))


def main() -> None:
    manifest = json.loads((NANGONGWAN / "pet.json").read_text(encoding="utf-8"))
    atlas = Image.open(NANGONGWAN / "spritesheet.webp").convert("RGBA")
    enter = action_frames(atlas, manifest["actions"]["moonlitChestnut"])
    resident = action_frames(atlas, manifest["actions"]["rooftopIdle"])
    if enter[-1].tobytes() != resident[0].tobytes():
        raise ValueError("Nangong Wan state boundary mismatch")

    ziling_regular = Image.open(ASSET / "identity-master-v4" / "ziling-main-neutral-192x208-v4a.png").convert("RGBA")
    ziling_white_old = Image.open(ASSET / "white-state-v1" / "ziling-white-seated-boundary-192x208-v1.png").convert("RGBA")
    nangongwan_boundary = enter[-1]
    items = [
        ("紫灵常态身份基准", ziling_regular),
        ("旧白衣边界（身份判废）", ziling_white_old),
        ("南宫婉状态边界质量参照", nangongwan_boundary),
    ]
    OUTPUT.mkdir(parents=True, exist_ok=True)
    nangongwan_boundary.save(OUTPUT / "nangongwan-rooftop-boundary.png", optimize=True)

    scale = 4
    label_height = 44
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    for dark, filename in ((False, "white-boundary-light-comparison-v3.jpg"), (True, "white-boundary-edge-comparison-v3.png")):
        board = Image.new("RGB", (len(items) * tile_width, tile_height), (22, 21, 26))
        draw = ImageDraw.Draw(board)
        for index, (label, frame) in enumerate(items):
            left = index * tile_width
            draw.text((left + 8, 9), f"{label}  bbox={frame.getchannel('A').getbbox()}", font=font(18), fill=(245, 243, 248))
            background = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
            background.alpha_composite(frame)
            board.paste(
                background.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST),
                (left, label_height),
            )
        if filename.endswith(".jpg"):
            board.save(OUTPUT / filename, quality=98, subsampling=0)
        else:
            board.save(OUTPUT / filename, optimize=True)

    crop_size = (420, 420)
    head_board = Image.new("RGB", (len(items) * crop_size[0], crop_size[1] + 42), (22, 21, 26))
    head_draw = ImageDraw.Draw(head_board)
    for index, (label, frame) in enumerate(items):
        left = index * crop_size[0]
        head_draw.text((left + 8, 8), label, font=font(18), fill=(245, 243, 248))
        crop = head_crop(frame)
        canvas = Image.new("RGBA", crop.size, (230, 229, 234, 255))
        canvas.alpha_composite(crop)
        canvas.thumbnail(crop_size, Image.Resampling.NEAREST)
        head_board.paste(canvas.convert("RGB"), (left + (crop_size[0] - canvas.width) // 2, 42))
    head_board.save(OUTPUT / "white-boundary-head-comparison-v3.png", optimize=True)

    audit = {
        "oldWhiteBoundaryStatus": "rejected as production identity; composition reference only",
        "oldWhiteBoundaryIssues": [
            "eyes are rounder and larger than the locked v4a adult identity",
            "hair ornament becomes a tall blue crown/bun",
            "rendering is glossier and more plastic than the regular sprite family",
        ],
        "nangongwanEnterBoundaryMatchesResident": True,
        "alphaBoxes": {label: frame.getchannel("A").getbbox() for label, frame in items},
    }
    (OUTPUT / "white-boundary-reference-audit-v3.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(audit, ensure_ascii=False))


if __name__ == "__main__":
    main()
