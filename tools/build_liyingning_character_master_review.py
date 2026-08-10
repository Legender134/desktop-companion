from pathlib import Path

from PIL import Image, ImageDraw


ROOT = Path(__file__).resolve().parents[1]
MASTER = ROOT / "tools/assets/liyingning/transparent/liyingning-character-master-v2.png"
OUTPUT = ROOT / "work/liyingning-preview/character-master-v2-review.jpg"
CELL = (192, 208)
PANEL_SIZE = (320, 300)
FOOTLINE = 204


def fit_to_cell(source: Image.Image) -> Image.Image:
    image = source.convert("RGBA")
    bbox = image.getchannel("A").point(lambda value: 255 if value >= 32 else 0).getbbox()
    if bbox is None:
        raise ValueError("character master is fully transparent")
    cropped = image.crop(bbox)
    scale = min(184 / cropped.width, 198 / cropped.height)
    resized = cropped.resize(
        (round(cropped.width * scale), round(cropped.height * scale)),
        Image.Resampling.LANCZOS,
    )
    frame = Image.new("RGBA", CELL, (0, 0, 0, 0))
    frame.alpha_composite(
        resized,
        ((CELL[0] - resized.width) // 2, FOOTLINE - resized.height),
    )
    return frame


def checker_panel() -> Image.Image:
    panel = Image.new("RGBA", PANEL_SIZE, (0, 0, 0, 255))
    draw = ImageDraw.Draw(panel)
    tile = 16
    colors = ((188, 194, 200, 255), (228, 232, 236, 255))
    for y in range(0, panel.height, tile):
        for x in range(0, panel.width, tile):
            color = colors[((x // tile) + (y // tile)) % 2]
            draw.rectangle((x, y, x + tile - 1, y + tile - 1), fill=color)
    return panel


def main() -> None:
    with Image.open(MASTER) as source:
        full = source.convert("RGBA")
    frame = fit_to_cell(full)
    canvas = Image.new("RGB", (PANEL_SIZE[0] * 4, PANEL_SIZE[1]), (235, 238, 241))

    panels = (
        (Image.new("RGBA", PANEL_SIZE, (210, 216, 220, 255)), "LIGHT", (30, 35, 40, 255)),
        (Image.new("RGBA", PANEL_SIZE, (25, 31, 39, 255)), "DARK", (240, 242, 245, 255)),
        (checker_panel(), "CHECKER", (30, 35, 40, 255)),
    )
    for column, (panel, label, text_color) in enumerate(panels):
        panel.alpha_composite(frame, ((panel.width - frame.width) // 2, 54))
        ImageDraw.Draw(panel).text((12, 12), label, fill=text_color)
        canvas.paste(panel.convert("RGB"), (column * PANEL_SIZE[0], 0))

    alpha_bbox = full.getchannel("A").point(lambda value: 255 if value >= 32 else 0).getbbox()
    if alpha_bbox is None:
        raise ValueError("character master is fully transparent")
    face_bottom = alpha_bbox[1] + max(1, round((alpha_bbox[3] - alpha_bbox[1]) * 0.42))
    face = full.crop((alpha_bbox[0], alpha_bbox[1], alpha_bbox[2], face_bottom))
    face.thumbnail((280, 245), Image.Resampling.LANCZOS)
    face_panel = Image.new("RGBA", PANEL_SIZE, (205, 212, 217, 255))
    face_panel.alpha_composite(face, ((PANEL_SIZE[0] - face.width) // 2, 42))
    ImageDraw.Draw(face_panel).text((12, 12), "FACE / HAIR", fill=(30, 35, 40, 255))
    canvas.paste(face_panel.convert("RGB"), (PANEL_SIZE[0] * 3, 0))

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(OUTPUT, quality=95)


if __name__ == "__main__":
    main()
