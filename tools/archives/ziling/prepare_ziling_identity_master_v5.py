from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
OUT_DIR = ASSET / "identity-master-v5"
SOURCES = {
    "候选 1": OUT_DIR / "ziling-main-neutral-alpha-v5-candidate1-system.png",
    "候选 2": OUT_DIR / "ziling-main-neutral-alpha-v5-candidate2-system.png",
    "候选 3": OUT_DIR / "ziling-main-neutral-alpha-v5-candidate3-system.png",
}
OLD_MASTER = ASSET / "identity-master-v4" / "ziling-main-neutral-192x208-v4a.png"
NANGONGWAN_SHEET = (
    ROOT
    / "src"
    / "shiyi_desktop_pet"
    / "resources"
    / "pets"
    / "nangongwan"
    / "spritesheet.webp"
)

CELL_SIZE = (192, 208)
TARGET_HEIGHT = 198
TOP = 4
SELECTED = "候选 3"


def ui_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = Path(r"C:\Windows\Fonts\msyh.ttc")
    if path.exists():
        return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


def remove_green(source: Image.Image) -> Image.Image:
    image = source.convert("RGBA")
    pixels = image.load()
    for y in range(image.height):
        for x in range(image.width):
            r, g, b, _ = pixels[x, y]
            green_score = g - max(r, b)
            if green_score >= 64 and g >= 120:
                alpha = 0
            elif green_score > 12 and g >= 90:
                alpha = round(255 * (64 - green_score) / 52)
            else:
                alpha = 255
            if alpha < 255:
                spill = max(0, g - max(r, b))
                g = max(0, g - round(spill * 0.9))
            pixels[x, y] = (r, g, b, alpha)
    return image


def alpha_bbox(image: Image.Image) -> tuple[int, int, int, int]:
    bbox = image.getchannel("A").getbbox()
    if bbox is None:
        raise ValueError("source has no visible pixels")
    return bbox


def place_in_cell(image: Image.Image) -> Image.Image:
    subject = image.crop(alpha_bbox(image))
    scale = TARGET_HEIGHT / subject.height
    width = max(1, round(subject.width * scale))
    if width > 184:
        scale = 184 / subject.width
        width = 184
    height = max(1, round(subject.height * scale))
    subject = subject.resize((width, height), Image.Resampling.LANCZOS)
    cell = Image.new("RGBA", CELL_SIZE, (0, 0, 0, 0))
    x = (CELL_SIZE[0] - width) // 2
    y = TOP + max(0, (TARGET_HEIGHT - height) // 2)
    cell.alpha_composite(subject, (x, y))
    return cell


def composite_on(image: Image.Image, color: tuple[int, int, int]) -> Image.Image:
    bg = Image.new("RGB", image.size, color)
    bg.paste(image, mask=image.getchannel("A"))
    return bg


def make_detail_review(alpha: Image.Image) -> Image.Image:
    bbox = alpha_bbox(alpha)
    x0, y0, x1, y1 = bbox
    regions = [
        ("头部、面纱与发饰", (x0 + 120, y0, x1 - 120, y0 + 360)),
        ("双手与腰饰", (x0 + 95, y0 + 430, x1 - 95, y0 + 700)),
        ("裙边、双脚与透明边缘", (x0, y1 - 330, x1, y1)),
    ]
    tile_w, tile_h = 620, 430
    board = Image.new("RGB", (tile_w * len(regions), tile_h), (232, 232, 236))
    draw = ImageDraw.Draw(board)
    font = ui_font(22)
    for index, (label, region) in enumerate(regions):
        crop = alpha.crop(region)
        bg = Image.new("RGB", crop.size, (246, 246, 248))
        bg.paste(crop, mask=crop.getchannel("A"))
        bg.thumbnail((tile_w - 32, tile_h - 62), Image.Resampling.LANCZOS)
        x = index * tile_w + (tile_w - bg.width) // 2
        y = 48 + (tile_h - 48 - bg.height) // 2
        board.paste(bg, (x, y))
        draw.text((index * tile_w + 14, 12), label, fill=(26, 26, 32), font=font)
    return board


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    cells: dict[str, Image.Image] = {}
    for label, source_path in SOURCES.items():
        alpha = Image.open(source_path).convert("RGBA")
        cell = place_in_cell(alpha)
        suffix = f"candidate{label[-1]}"
        cell.save(OUT_DIR / f"ziling-main-neutral-192x208-v5-{suffix}.png")
        cells[label] = cell

    old = Image.open(OLD_MASTER).convert("RGBA")
    nangongwan = Image.open(NANGONGWAN_SHEET).convert("RGBA").crop((0, 0, 192, 208))
    figures = [
        ("旧紫灵 v4a", old),
        ("新紫灵 v5 候选 1", cells["候选 1"]),
        ("新紫灵 v5 候选 2", cells["候选 2"]),
        ("新紫灵 v5 候选 3", cells["候选 3"]),
        ("南宫婉", nangongwan),
    ]

    scale = 3
    pad = 24
    label_h = 42
    tile_w = CELL_SIZE[0] * scale
    tile_h = CELL_SIZE[1] * scale
    board = Image.new("RGB", (pad * 6 + tile_w * 5, pad * 2 + label_h + tile_h), (235, 235, 239))
    draw = ImageDraw.Draw(board)
    font = ui_font(20)
    for idx, (label, figure) in enumerate(figures):
        x = pad + idx * (tile_w + pad)
        y = pad + label_h
        rendered = composite_on(figure, (245, 245, 248)).resize((tile_w, tile_h), Image.Resampling.NEAREST)
        board.paste(rendered, (x, y))
        draw.text((x + 8, pad + 5), label, fill=(28, 28, 34), font=font)
    board.save(OUT_DIR / "ziling-v5-candidates-vs-old-vs-nangongwan.png")

    for label, figure in figures:
        bbox = alpha_bbox(figure)
        w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
        print(f"{label}: bbox={bbox} size={w}x{h} ratio={w / h:.3f}")

    selected_alpha = Image.open(SOURCES[SELECTED]).convert("RGBA")
    make_detail_review(selected_alpha).save(OUT_DIR / "ziling-v5-candidate3-detail-review.png")

    selected_green = OUT_DIR / "ziling-main-neutral-green-v5-candidate3.png"
    selected_alpha_path = SOURCES[SELECTED]
    final_green = OUT_DIR / "ziling-main-neutral-green-v5.png"
    final_alpha = OUT_DIR / "ziling-main-neutral-alpha-v5.png"
    final_cell = OUT_DIR / "ziling-main-neutral-192x208-v5.png"
    shutil.copy2(selected_green, final_green)
    shutil.copy2(selected_alpha_path, final_alpha)
    cells[SELECTED].save(final_cell)

    source_bbox = alpha_bbox(selected_alpha)
    cell_bbox = alpha_bbox(cells[SELECTED])
    source_alpha = selected_alpha.getchannel("A")
    audit = {
        "selectedCandidate": SELECTED,
        "status": "master-approved-by-internal-qa-awaiting-user-visual-approval",
        "sourceSize": list(selected_alpha.size),
        "sourceAlphaBbox": list(source_bbox),
        "runtimeCellSize": list(CELL_SIZE),
        "runtimeAlphaBbox": list(cell_bbox),
        "runtimeVisibleSize": [cell_bbox[2] - cell_bbox[0], cell_bbox[3] - cell_bbox[1]],
        "runtimeWidthHeightRatio": round(
            (cell_bbox[2] - cell_bbox[0]) / (cell_bbox[3] - cell_bbox[1]), 3
        ),
        "transparentCorners": [
            cells[SELECTED].getpixel((0, 0))[3],
            cells[SELECTED].getpixel((CELL_SIZE[0] - 1, 0))[3],
            cells[SELECTED].getpixel((0, CELL_SIZE[1] - 1))[3],
            cells[SELECTED].getpixel((CELL_SIZE[0] - 1, CELL_SIZE[1] - 1))[3],
        ],
        "sourceAlphaExtrema": list(source_alpha.getextrema()),
        "sha256": {
            "green": hashlib.sha256(final_green.read_bytes()).hexdigest(),
            "alpha": hashlib.sha256(final_alpha.read_bytes()).hexdigest(),
            "runtimeCell": hashlib.sha256(final_cell.read_bytes()).hexdigest(),
        },
        "actionsGenerated": False,
        "existingRuntimeModified": False,
    }
    (OUT_DIR / "ziling-identity-master-v5-audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
