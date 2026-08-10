from pathlib import Path

from PIL import Image, ImageDraw


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "work/liyingning-preview/character-master-v3-cold-face-variants-review.jpg"
SOURCES = (
    ("BASELINE", ROOT / "tools/assets/liyingning/transparent/liyingning-character-master-v2.png"),
    ("A  COLD CALM", ROOT / "tools/assets/liyingning/transparent/liyingning-character-master-v3-a-cold-calm.png"),
    ("B  ANIME COLD", ROOT / "tools/assets/liyingning/transparent/liyingning-character-master-v3-b-anime-cold.png"),
    ("C  CONSERVATIVE", ROOT / "tools/assets/liyingning/transparent/liyingning-character-master-v3-c-conservative.png"),
)
PANEL = (320, 620)
CELL = (192, 208)
FOOTLINE = 204


def alpha_bbox(image: Image.Image) -> tuple[int, int, int, int]:
    bbox = image.getchannel("A").point(lambda value: 255 if value >= 32 else 0).getbbox()
    if bbox is None:
        raise ValueError("character image is fully transparent")
    return bbox


def face_crop(image: Image.Image) -> Image.Image:
    bbox = alpha_bbox(image)
    center_x = (bbox[0] + bbox[2]) // 2
    face_width = round((bbox[2] - bbox[0]) * 0.60)
    bottom = bbox[1] + round((bbox[3] - bbox[1]) * 0.44)
    face = image.crop((center_x - face_width // 2, bbox[1], center_x + face_width // 2, bottom))
    face.thumbnail((286, 310), Image.Resampling.LANCZOS)
    return face


def fit_to_cell(image: Image.Image) -> Image.Image:
    subject = image.crop(alpha_bbox(image))
    scale = min(184 / subject.width, 198 / subject.height)
    subject = subject.resize(
        (round(subject.width * scale), round(subject.height * scale)),
        Image.Resampling.LANCZOS,
    )
    frame = Image.new("RGBA", CELL, (0, 0, 0, 0))
    frame.alpha_composite(subject, ((CELL[0] - subject.width) // 2, FOOTLINE - subject.height))
    return frame


def checker(size: tuple[int, int], tile: int = 16) -> Image.Image:
    image = Image.new("RGBA", size, (0, 0, 0, 255))
    draw = ImageDraw.Draw(image)
    colors = ((190, 196, 202, 255), (228, 232, 236, 255))
    for y in range(0, size[1], tile):
        for x in range(0, size[0], tile):
            draw.rectangle(
                (x, y, x + tile - 1, y + tile - 1),
                fill=colors[((x // tile) + (y // tile)) % 2],
            )
    return image


def main() -> None:
    canvas = Image.new("RGB", (PANEL[0] * len(SOURCES), PANEL[1]), (222, 226, 230))
    for column, (label, path) in enumerate(SOURCES):
        with Image.open(path) as source:
            image = source.convert("RGBA")
        panel = Image.new("RGBA", PANEL, (210, 216, 220, 255))
        face = face_crop(image)
        panel.alpha_composite(face, ((PANEL[0] - face.width) // 2, 42))
        full_background = checker((PANEL[0], 250))
        full = fit_to_cell(image)
        full_background.alpha_composite(full, ((PANEL[0] - CELL[0]) // 2, 26))
        panel.alpha_composite(full_background, (0, 370))
        ImageDraw.Draw(panel).text((12, 12), label, fill=(28, 32, 38, 255))
        canvas.paste(panel.convert("RGB"), (column * PANEL[0], 0))
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(OUTPUT, quality=95)


if __name__ == "__main__":
    main()
