from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
PET = ROOT / "tools" / "archives" / "nangongwan-complete-showcase-v2.4.6"
OUTPUT = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "white-state-v3" / "transition-reference"
CELL = (192, 208)


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def action_frames(atlas: Image.Image, action: dict[str, object]) -> list[Image.Image]:
    start = int(action["row"]) * 16 + int(action.get("startColumn", 0))
    frames: list[Image.Image] = []
    for offset in range(int(action["frameCount"])):
        index = start + offset
        row, column = divmod(index, 16)
        frames.append(atlas.crop((column * CELL[0], row * CELL[1], (column + 1) * CELL[0], (row + 1) * CELL[1])))
    return frames


def board(actions: dict[str, list[Image.Image]]) -> Image.Image:
    scale = 3
    columns = 6
    label_height = 38
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    canvas = Image.new("RGB", (columns * tile_width, len(actions) * 3 * tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(canvas)
    for action_row, (action, frames) in enumerate(actions.items()):
        for index, frame in enumerate(frames):
            left = index % columns * tile_width
            top = (action_row * 3 + index // columns) * tile_height
            draw.text((left + 7, top + 7), f"{action} f{index:02d}", font=font(17), fill=(245, 243, 248))
            bg = Image.new("RGBA", CELL, (230, 229, 234, 255))
            bg.alpha_composite(frame)
            canvas.paste(bg.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST), (left, top + label_height))
    return canvas


def main() -> None:
    manifest = json.loads((PET / "pet.json").read_text(encoding="utf-8"))
    atlas = Image.open(PET / manifest["spritesheetPath"]).convert("RGBA")
    actions = {name: action_frames(atlas, manifest["actions"][name]) for name in ("moonlitChestnut", "rooftopExit")}
    OUTPUT.mkdir(parents=True, exist_ok=True)
    board(actions).save(OUTPUT / "nangongwan-state-transition-light-reference-v3.jpg", quality=98, subsampling=0)
    report = {
        name: {
            "frameCount": len(frames),
            "durationMs": sum(manifest["actions"][name]["frameDurations"]),
            "alphaBoxes": [frame.getchannel("A").getbbox() for frame in frames],
        }
        for name, frames in actions.items()
    }
    (OUTPUT / "nangongwan-state-transition-reference-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({name: {"frameCount": data["frameCount"], "durationMs": data["durationMs"]} for name, data in report.items()}, ensure_ascii=False))


if __name__ == "__main__":
    main()
