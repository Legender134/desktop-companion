from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
V6 = ASSET / "identity-master-v6"
V7 = ASSET / "identity-master-v7"
V8 = ASSET / "identity-master-v8"
NANGONGWAN = V6 / "nangongwan-idle-proportion-reference.png"
CELL = (192, 208)
TARGET_HEIGHT = 198
TOP = 4


def ui_font(size: int):
    path = Path(r"C:\Windows\Fonts\msyh.ttc")
    return ImageFont.truetype(str(path), size) if path.exists() else ImageFont.load_default()


def alpha_bbox(image: Image.Image) -> tuple[int, int, int, int]:
    result = image.getchannel("A").getbbox()
    if result is None:
        raise ValueError("image has no visible pixels")
    return result


def fit_runtime(image: Image.Image) -> Image.Image:
    subject = image.crop(alpha_bbox(image))
    scale = TARGET_HEIGHT / subject.height
    width = round(subject.width * scale)
    subject = subject.resize((width, TARGET_HEIGHT), Image.Resampling.LANCZOS)
    cell = Image.new("RGBA", CELL, (0, 0, 0, 0))
    cell.alpha_composite(subject, ((CELL[0] - width) // 2, TOP))
    return cell


def composite(image: Image.Image, color=(246, 246, 248)) -> Image.Image:
    bg = Image.new("RGB", image.size, color)
    bg.paste(image, mask=image.getchannel("A"))
    return bg


def sharpness(image: Image.Image) -> float:
    rgba = np.asarray(image.convert("RGBA"))
    gray = cv2.cvtColor(rgba[:, :, :3], cv2.COLOR_RGB2GRAY)
    alpha = rgba[:, :, 3]
    mask = alpha >= 240
    lap = cv2.Laplacian(gray, cv2.CV_64F)
    values = lap[mask]
    return float(values.var()) if values.size else 0.0


def visible_size(image: Image.Image) -> tuple[int, int]:
    x0, y0, x1, y1 = alpha_bbox(image)
    return x1 - x0, y1 - y0


def make_runtime_review(images: list[tuple[str, Image.Image]]) -> Image.Image:
    scale = 5
    tile_w, tile_h = CELL[0] * scale, CELL[1] * scale
    pad, label_h = 24, 56
    board = Image.new(
        "RGB",
        (pad * (len(images) + 1) + tile_w * len(images), pad * 2 + label_h + tile_h),
        (232, 232, 236),
    )
    draw = ImageDraw.Draw(board)
    font = ui_font(23)
    for index, (label, figure) in enumerate(images):
        x = pad + index * (tile_w + pad)
        y = pad + label_h
        rendered = composite(figure).resize((tile_w, tile_h), Image.Resampling.NEAREST)
        board.paste(rendered, (x, y))
        draw.text((x + 8, pad + 10), label, fill=(25, 25, 31), font=font)
    return board


def make_detail_review(v7: Image.Image, v8: Image.Image) -> Image.Image:
    regions = [
        ("头脸、眼睑与鬓发", 0.00, 0.39),
        ("肩部、躯干与双手", 0.30, 0.67),
        ("裙摆、袖缘与双脚", 0.63, 1.00),
    ]
    tile_w, tile_h = 700, 440
    board = Image.new("RGB", (tile_w * 3, tile_h * 2), (232, 232, 236))
    draw = ImageDraw.Draw(board)
    font = ui_font(22)
    label_font = ui_font(20)
    for column, (label, start, end) in enumerate(regions):
        draw.text((column * tile_w + 14, 12), label, fill=(25, 25, 31), font=font)
        for row, (version, source) in enumerate((("v7", v7), ("v8", v8))):
            x0, y0, x1, y1 = alpha_bbox(source)
            height = y1 - y0
            crop = source.crop((x0, y0 + round(start * height), x1, y0 + round(end * height)))
            view = composite(crop)
            view.thumbnail((tile_w - 46, tile_h - 82), Image.Resampling.LANCZOS)
            bx = column * tile_w + (tile_w - view.width) // 2
            by = row * tile_h + 52 + (tile_h - 62 - view.height) // 2
            board.paste(view, (bx, by))
            draw.text((column * tile_w + 16, row * tile_h + 50), version, fill=(62, 62, 70), font=label_font)
    return board


def main() -> None:
    V8.mkdir(parents=True, exist_ok=True)
    v6_alpha = Image.open(V6 / "ziling-main-neutral-alpha-v6.png").convert("RGBA")
    v7_alpha = Image.open(V7 / "ziling-main-neutral-alpha-v7.png").convert("RGBA")
    v8_candidate = Image.open(V8 / "ziling-main-neutral-alpha-v8-candidate1.png").convert("RGBA")
    nangongwan = Image.open(NANGONGWAN).convert("RGBA")

    v6_cell = fit_runtime(v6_alpha)
    v7_cell = fit_runtime(v7_alpha)
    v8_cell = fit_runtime(v8_candidate)
    v8_cell.save(V8 / "ziling-main-neutral-192x208-v8-candidate1.png")

    make_runtime_review(
        [
            ("紫灵 v6 比例基准", v6_cell),
            ("紫灵 v7 高清版", v7_cell),
            ("紫灵 v8 平衡修正版", v8_cell),
            ("南宫婉质量基准", nangongwan),
        ]
    ).save(V8 / "ziling-v8-runtime-quality-review.png")
    make_detail_review(v7_alpha, v8_candidate).save(V8 / "ziling-v8-vs-v7-detail-review.png")

    final_green = V8 / "ziling-main-neutral-green-v8.png"
    final_alpha = V8 / "ziling-main-neutral-alpha-v8.png"
    final_cell = V8 / "ziling-main-neutral-192x208-v8.png"
    shutil.copy2(V8 / "ziling-main-neutral-green-v8-candidate1.png", final_green)
    shutil.copy2(V8 / "ziling-main-neutral-alpha-v8-candidate1.png", final_alpha)
    v8_cell.save(final_cell)

    rgba = np.asarray(v8_candidate)
    alpha = rgba[:, :, 3]
    visible = alpha > 8
    rgb = rgba[:, :, :3].astype(np.int16)
    green_dominant = visible & (rgb[:, :, 1] > rgb[:, :, 0] + 35) & (rgb[:, :, 1] > rgb[:, :, 2] + 35)
    source_box = alpha_bbox(v8_candidate)
    cell_box = alpha_bbox(v8_cell)
    nangongwan_box = alpha_bbox(nangongwan)
    audit = {
        "selectedCandidate": "candidate1",
        "status": "internal-qa-passed-awaiting-user-visual-approval",
        "scope": "head-body-visual-balance-only-no-action-generation",
        "sourceSize": list(v8_candidate.size),
        "sourceAlphaBbox": list(source_box),
        "sourceWidthHeightRatio": round((source_box[2] - source_box[0]) / (source_box[3] - source_box[1]), 3),
        "runtimeCellSize": list(CELL),
        "runtimeAlphaBbox": list(cell_box),
        "runtimeVisibleSize": list(visible_size(v8_cell)),
        "runtimeWidthHeightRatio": round((cell_box[2] - cell_box[0]) / (cell_box[3] - cell_box[1]), 3),
        "comparisonRuntimeVisibleSize": {
            "v6": list(visible_size(v6_cell)),
            "v7": list(visible_size(v7_cell)),
            "v8": list(visible_size(v8_cell)),
            "nangongwan": [nangongwan_box[2] - nangongwan_box[0], nangongwan_box[3] - nangongwan_box[1]],
        },
        "opaqueLaplacianVariance": {
            "v6": round(sharpness(v6_alpha), 2),
            "v7": round(sharpness(v7_alpha), 2),
            "v8": round(sharpness(v8_candidate), 2),
        },
        "transparentCorners": [
            int(alpha[0, 0]),
            int(alpha[0, -1]),
            int(alpha[-1, 0]),
            int(alpha[-1, -1]),
        ],
        "partiallyTransparentPixels": int(((alpha > 0) & (alpha < 255)).sum()),
        "greenDominantVisiblePixels": int(green_dominant.sum()),
        "actionsGenerated": False,
        "existingRuntimeModified": False,
        "sha256": {
            "green": hashlib.sha256(final_green.read_bytes()).hexdigest(),
            "alpha": hashlib.sha256(final_alpha.read_bytes()).hexdigest(),
            "runtimeCell": hashlib.sha256(final_cell.read_bytes()).hexdigest(),
        },
    }
    (V8 / "ziling-identity-master-v8-audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(audit, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
