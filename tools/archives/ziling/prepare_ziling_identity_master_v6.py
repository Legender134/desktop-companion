from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
V6 = ASSET / "identity-master-v6"
CELL = (192, 208)


def font(size: int):
    path = Path(r"C:\Windows\Fonts\msyh.ttc")
    return ImageFont.truetype(str(path), size) if path.exists() else ImageFont.load_default()


def bbox(image: Image.Image):
    result = image.getchannel("A").getbbox()
    if result is None:
        raise ValueError("no visible pixels")
    return result


def fit(image: Image.Image, target_height: int = 198) -> Image.Image:
    subject = image.crop(bbox(image))
    scale = target_height / subject.height
    size = (round(subject.width * scale), target_height)
    subject = subject.resize(size, Image.Resampling.LANCZOS)
    result = Image.new("RGBA", CELL, (0, 0, 0, 0))
    result.alpha_composite(subject, ((CELL[0] - size[0]) // 2, 4))
    return result


def on_bg(image: Image.Image, color=(246, 246, 248)):
    bg = Image.new("RGB", image.size, color)
    bg.paste(image, mask=image.getchannel("A"))
    return bg


def detail_review(alpha: Image.Image):
    x0, y0, x1, y1 = bbox(alpha)
    regions = [
        ("头脸、面纱、发饰", (x0 + 80, y0, x1 - 80, y0 + 390)),
        ("腰线与双手", (x0 + 95, y0 + 370, x1 - 95, y0 + 690)),
        ("袖缘、裙边和双脚", (x0, y1 - 400, x1, y1)),
    ]
    tile_w, tile_h = 620, 450
    board = Image.new("RGB", (tile_w * 3, tile_h), (232, 232, 236))
    draw = ImageDraw.Draw(board)
    fnt = font(22)
    for i, (label, region) in enumerate(regions):
        crop = alpha.crop(region)
        view = on_bg(crop)
        view.thumbnail((tile_w - 30, tile_h - 66), Image.Resampling.LANCZOS)
        x = i * tile_w + (tile_w - view.width) // 2
        y = 52 + (tile_h - 52 - view.height) // 2
        board.paste(view, (x, y))
        draw.text((i * tile_w + 14, 14), label, fill=(28, 28, 34), font=fnt)
    return board


def main():
    v6c1 = fit(Image.open(V6 / "ziling-main-neutral-alpha-v6-candidate1.png").convert("RGBA"))
    v6c1.save(V6 / "ziling-main-neutral-192x208-v6-candidate1.png")
    v6c2 = fit(Image.open(V6 / "ziling-main-neutral-alpha-v6-candidate2.png").convert("RGBA"))
    v6c2.save(V6 / "ziling-main-neutral-192x208-v6-candidate2.png")
    v5 = Image.open(ASSET / "identity-master-v5" / "ziling-main-neutral-192x208-v5.png").convert("RGBA")
    old = Image.open(ASSET / "identity-master-v4" / "ziling-main-neutral-192x208-v4a.png").convert("RGBA")
    nw = Image.open(V6 / "nangongwan-idle-proportion-reference.png").convert("RGBA")
    figures = [
        ("旧紫灵", old),
        ("v5 立绘感", v5),
        ("v6 候选 1", v6c1),
        ("v6 候选 2", v6c2),
        ("南宫婉", nw),
    ]

    scale = 4
    tile = (CELL[0] * scale, CELL[1] * scale)
    pad, label_h = 28, 48
    board = Image.new("RGB", (pad * 6 + tile[0] * 5, pad * 2 + label_h + tile[1]), (232, 232, 236))
    draw = ImageDraw.Draw(board)
    fnt = font(22)
    for i, (label, image) in enumerate(figures):
        x = pad + i * (tile[0] + pad)
        y = pad + label_h
        view = on_bg(image).resize(tile, Image.Resampling.NEAREST)
        board.paste(view, (x, y))
        draw.text((x + 8, pad + 8), label, fill=(28, 28, 34), font=fnt)
        box = bbox(image)
        w, h = box[2] - box[0], box[3] - box[1]
        print(label, box, f"{w}x{h}", f"ratio={w/h:.3f}")
    board.save(V6 / "ziling-v6-candidates-vs-v5-old-nangongwan.png")
    detail_review(
        Image.open(V6 / "ziling-main-neutral-alpha-v6-candidate2.png").convert("RGBA")
    ).save(V6 / "ziling-v6-candidate2-detail-review.png")

    final_green = V6 / "ziling-main-neutral-green-v6.png"
    final_alpha = V6 / "ziling-main-neutral-alpha-v6.png"
    final_cell = V6 / "ziling-main-neutral-192x208-v6.png"
    shutil.copy2(V6 / "ziling-main-neutral-green-v6-candidate2.png", final_green)
    shutil.copy2(V6 / "ziling-main-neutral-alpha-v6-candidate2.png", final_alpha)
    v6c2.save(final_cell)

    source = Image.open(final_alpha).convert("RGBA")
    source_bbox = bbox(source)
    cell_bbox = bbox(v6c2)
    audit = {
        "selectedCandidate": "candidate2",
        "status": "internal-qa-passed-awaiting-user-visual-approval",
        "designTarget": "nangongwan-family-desktop-pet-language",
        "rejectedPriorMaster": {
            "version": "v5",
            "reason": "miniature-full-length-illustration-not-desktop-pet",
        },
        "sourceSize": list(source.size),
        "sourceAlphaBbox": list(source_bbox),
        "runtimeCellSize": list(CELL),
        "runtimeAlphaBbox": list(cell_bbox),
        "runtimeVisibleSize": [cell_bbox[2] - cell_bbox[0], cell_bbox[3] - cell_bbox[1]],
        "runtimeWidthHeightRatio": round(
            (cell_bbox[2] - cell_bbox[0]) / (cell_bbox[3] - cell_bbox[1]), 3
        ),
        "nangongwanReference": {
            "runtimeAlphaBbox": list(bbox(nw)),
            "runtimeVisibleSize": [bbox(nw)[2] - bbox(nw)[0], bbox(nw)[3] - bbox(nw)[1]],
        },
        "transparentCorners": [
            v6c2.getpixel((0, 0))[3],
            v6c2.getpixel((CELL[0] - 1, 0))[3],
            v6c2.getpixel((0, CELL[1] - 1))[3],
            v6c2.getpixel((CELL[0] - 1, CELL[1] - 1))[3],
        ],
        "actionsGenerated": False,
        "existingRuntimeModified": False,
        "sha256": {
            "green": hashlib.sha256(final_green.read_bytes()).hexdigest(),
            "alpha": hashlib.sha256(final_alpha.read_bytes()).hexdigest(),
            "runtimeCell": hashlib.sha256(final_cell.read_bytes()).hexdigest(),
        },
    }
    (V6 / "ziling-identity-master-v6-audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
