from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
CELL = (192, 208)
NANGONGWAN = ROOT / "tools" / "archives" / "nangongwan-complete-showcase-v2.4.6"
OUTPUT = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "quality-reference-v1"


def font(size: int) -> ImageFont.ImageFont:
    for candidate in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if candidate.exists():
            return ImageFont.truetype(str(candidate), size)
    return ImageFont.load_default()


def cell(atlas: Image.Image, row: int, column: int) -> Image.Image:
    columns = atlas.width // CELL[0]
    index = row * columns + column
    y, x = divmod(index, columns)
    return atlas.crop((x * CELL[0], y * CELL[1], (x + 1) * CELL[0], (y + 1) * CELL[1]))


def action_frames(atlas: Image.Image, action: dict[str, object]) -> list[Image.Image]:
    columns = atlas.width // CELL[0]
    start = int(action["row"]) * columns + int(action.get("startColumn", 0))
    frames: list[Image.Image] = []
    for offset in range(int(action["frameCount"])):
        row, column = divmod(start + offset, columns)
        frames.append(cell(atlas, row, column))
    return frames


def composite(frame: Image.Image, background: tuple[int, int, int, int]) -> Image.Image:
    tile = Image.new("RGBA", CELL, background)
    tile.alpha_composite(frame)
    return tile


def main() -> None:
    manifest = json.loads((NANGONGWAN / "pet.json").read_text(encoding="utf-8"))
    atlas = Image.open(NANGONGWAN / "spritesheet.webp").convert("RGBA")
    selections = {
        "idle": (0, 2, 4, 6),
        "moveRight": (0, 2, 4, 6),
        "relievedSmile": (0, 2, 4, 6),
        "foldArms": (0, 2, 4, 6),
        "listen": (0, 2, 4, 6),
        "observe": (0, 3, 6, 9),
        "gaze": (0, 8, 16, 24, 32, 40, 48, 56),
    }
    label_height = 34
    columns = 8
    scale = 3
    row_height = label_height + CELL[1] * scale
    board = Image.new("RGB", (columns * CELL[0] * scale, len(selections) * row_height), (26, 24, 31))
    draw = ImageDraw.Draw(board)
    label_font = font(20)
    audit: dict[str, object] = {"source": str(NANGONGWAN / "spritesheet.webp"), "actions": {}}
    for row_index, (name, indices) in enumerate(selections.items()):
        frames = action_frames(atlas, manifest["actions"][name])
        top = row_index * row_height
        draw.text((9, top + 6), f"南宫婉 {name} selected={indices}", fill=(245, 242, 248), font=label_font)
        selected = [frames[index] for index in indices]
        for column, frame in enumerate(selected):
            tile = composite(frame, (232, 231, 235, 255)).resize(
                (CELL[0] * scale, CELL[1] * scale), Image.Resampling.NEAREST
            )
            board.paste(tile.convert("RGB"), (column * CELL[0] * scale, top + label_height))
        boxes = [frame.getchannel("A").getbbox() for frame in selected]
        audit["actions"][name] = {"indices": indices, "alphaBoxes": boxes}
    OUTPUT.mkdir(parents=True, exist_ok=True)
    board.save(OUTPUT / "nangongwan-runtime-quality-reference-v1.jpg", quality=96, subsampling=0)
    (OUTPUT / "audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
