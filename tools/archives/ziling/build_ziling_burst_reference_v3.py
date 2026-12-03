from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
PET = ROOT / "tools" / "archives" / "nangongwan-complete-showcase-v2.4.6"
OUTPUT = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "quality-gate-v3" / "burst-reference-v3"
CELL = (192, 208)


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def main() -> None:
    manifest = json.loads((PET / "pet.json").read_text(encoding="utf-8"))
    atlas = Image.open(PET / manifest["spritesheetPath"]).convert("RGBA")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    sheet = Image.new("RGB", (10 * CELL[0] * 3, 2 * (42 + CELL[1] * 3)), (230, 229, 234))
    draw = ImageDraw.Draw(sheet)
    title_font = font(21)
    small_font = font(16)
    for action_row, action in enumerate(("burstRight", "burstLeft")):
        entry = manifest["actions"][action]
        row = int(entry["row"])
        start_column = int(entry.get("startColumn", 0))
        top = action_row * (42 + CELL[1] * 3)
        for index in range(int(entry["frameCount"])):
            cursor = row * (atlas.width // CELL[0]) + start_column + index
            source_row, source_column = divmod(cursor, atlas.width // CELL[0])
            frame = atlas.crop(
                (
                    source_column * CELL[0],
                    source_row * CELL[1],
                    (source_column + 1) * CELL[0],
                    (source_row + 1) * CELL[1],
                )
            )
            frame.save(OUTPUT / f"nangongwan-{action}-{index:02d}.png", optimize=True)
            left = index * CELL[0] * 3
            canvas = Image.new("RGBA", CELL, (230, 229, 234, 255))
            canvas.alpha_composite(frame)
            sheet.paste(
                canvas.convert("RGB").resize((CELL[0] * 3, CELL[1] * 3), Image.Resampling.NEAREST),
                (left, top + 42),
            )
            marker = " travel" if entry["travelStartFrame"] <= index <= entry["travelEndFrame"] else ""
            draw.text((left + 7, top + 7), f"{action} f{index:02d}{marker}", font=small_font, fill=(32, 29, 37))
        draw.text((8, top + 7), "", font=title_font, fill=(32, 29, 37))
    sheet.save(OUTPUT / "nangongwan-burst-runtime-reference-v3.jpg", quality=98, subsampling=0)
    print(json.dumps({"actions": ["burstRight", "burstLeft"], "frames": 20}, ensure_ascii=False))


if __name__ == "__main__":
    main()
