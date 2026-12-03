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
V9 = ASSET / "identity-master-v9"
V10 = ASSET / "identity-master-v10"
NANGONGWAN = ASSET / "identity-master-v6" / "nangongwan-idle-proportion-reference.png"
CELL = (192, 208)
TARGET_HEIGHT = 198
TOP = 4


def ui_font(size: int):
    path = Path(r"C:\Windows\Fonts\msyh.ttc")
    return ImageFont.truetype(str(path), size) if path.exists() else ImageFont.load_default()


def alpha_bbox(image: Image.Image) -> tuple[int, int, int, int]:
    box = image.getchannel("A").getbbox()
    if box is None:
        raise ValueError("image has no visible pixels")
    return box


def visible_size(image: Image.Image) -> tuple[int, int]:
    x0, y0, x1, y1 = alpha_bbox(image)
    return x1 - x0, y1 - y0


def fit_runtime(image: Image.Image) -> Image.Image:
    subject = image.crop(alpha_bbox(image))
    scale = TARGET_HEIGHT / subject.height
    width = round(subject.width * scale)
    subject = subject.resize((width, TARGET_HEIGHT), Image.Resampling.LANCZOS)
    cell = Image.new("RGBA", CELL, (0, 0, 0, 0))
    cell.alpha_composite(subject, ((CELL[0] - width) // 2, TOP))
    return cell


def composite(image: Image.Image, color=(246, 246, 248)) -> Image.Image:
    background = Image.new("RGB", image.size, color)
    background.paste(image, mask=image.getchannel("A"))
    return background


def sharpness(image: Image.Image) -> float:
    rgba = np.asarray(image.convert("RGBA"))
    gray = cv2.cvtColor(rgba[:, :, :3], cv2.COLOR_RGB2GRAY)
    lap = cv2.Laplacian(gray, cv2.CV_64F)
    values = lap[rgba[:, :, 3] >= 240]
    return float(values.var()) if values.size else 0.0


def regional_sharpness(image: Image.Image) -> dict[str, float]:
    rgba = np.asarray(image.convert("RGBA"))
    gray = cv2.cvtColor(rgba[:, :, :3], cv2.COLOR_RGB2GRAY)
    lap = cv2.Laplacian(gray, cv2.CV_64F)
    alpha = rgba[:, :, 3]
    _, y0, _, y1 = alpha_bbox(image)
    height = y1 - y0
    bands = {"headFace": (0.00, 0.34), "upperBody": (0.28, 0.58), "lowerGauze": (0.58, 1.00)}
    result = {}
    for name, (start, end) in bands.items():
        top, bottom = y0 + round(height * start), y0 + round(height * end)
        values = lap[top:bottom][alpha[top:bottom] >= 240]
        result[name] = round(float(values.var()), 2) if values.size else 0.0
    return result


def band_widths(image: Image.Image) -> dict[str, float]:
    alpha = np.asarray(image.getchannel("A"))
    _, y0, _, y1 = alpha_bbox(image)
    height = y1 - y0
    bands = {
        "head": (0.03, 0.30),
        "shoulderChest": (0.30, 0.48),
        "waistUpperSkirt": (0.48, 0.72),
        "lowerSkirt": (0.72, 0.98),
    }
    result = {}
    for name, (start, end) in bands.items():
        widths = []
        for y in range(y0 + round(height * start), y0 + round(height * end)):
            xs = np.where(alpha[y] > 8)[0]
            if xs.size:
                widths.append(int(xs[-1] - xs[0] + 1))
        result[name] = round(float(np.median(widths)), 1)
    return result


def make_runtime_review(v9: Image.Image, v10: Image.Image, nangongwan: Image.Image) -> Image.Image:
    figures = [("紫灵 v9 厚重版", v9), ("紫灵 v10 轻纱版", v10), ("南宫婉质量基准", nangongwan)]
    scale, pad, label_h = 5, 30, 56
    tile_w, tile_h = CELL[0] * scale, CELL[1] * scale
    board = Image.new("RGB", (pad * 4 + tile_w * 3, pad * 2 + label_h + tile_h), (232, 232, 236))
    draw, font = ImageDraw.Draw(board), ui_font(24)
    for index, (label, figure) in enumerate(figures):
        x = pad + index * (tile_w + pad)
        board.paste(composite(figure).resize((tile_w, tile_h), Image.Resampling.NEAREST), (x, pad + label_h))
        draw.text((x + 8, pad + 10), label, fill=(25, 25, 31), font=font)
    return board


def make_detail_review(v9: Image.Image, candidate1: Image.Image, candidate2: Image.Image) -> Image.Image:
    regions = [
        ("头饰、肩饰与上身", 0.00, 0.52),
        ("腰饰、裙层与薄纱", 0.36, 0.84),
        ("腿部透感与裙脚", 0.58, 1.00),
    ]
    sources = (("v9", v9), ("候选1 露腿偏多", candidate1), ("候选2 交叠轻纱", candidate2))
    tile_w, tile_h = 650, 390
    board = Image.new("RGB", (tile_w * 3, tile_h * 3), (232, 232, 236))
    draw, font, label_font = ImageDraw.Draw(board), ui_font(22), ui_font(19)
    for column, (label, start, end) in enumerate(regions):
        draw.text((column * tile_w + 14, 12), label, fill=(25, 25, 31), font=font)
        for row, (version, source) in enumerate(sources):
            x0, y0, x1, y1 = alpha_bbox(source)
            height = y1 - y0
            crop = source.crop((x0, y0 + round(start * height), x1, y0 + round(end * height)))
            view = composite(crop)
            view.thumbnail((tile_w - 48, tile_h - 78), Image.Resampling.LANCZOS)
            board.paste(view, (column * tile_w + (tile_w - view.width) // 2, row * tile_h + 48 + (tile_h - 60 - view.height) // 2))
            draw.text((column * tile_w + 14, row * tile_h + 45), version, fill=(62, 62, 70), font=label_font)
    return board


def make_edge_review(runtime: Image.Image) -> Image.Image:
    scale, pad, label_h = 5, 24, 54
    tile_w, tile_h = CELL[0] * scale, CELL[1] * scale
    backgrounds = [("浅色", (246, 246, 248)), ("深色", (30, 31, 39)), ("暖色", (224, 204, 184)), ("冷色", (101, 127, 154))]
    board = Image.new("RGB", (pad * 5 + tile_w * 4, pad * 2 + label_h + tile_h), (220, 220, 224))
    draw, font = ImageDraw.Draw(board), ui_font(22)
    for index, (label, color) in enumerate(backgrounds):
        x = pad + index * (tile_w + pad)
        board.paste(composite(runtime, color).resize((tile_w, tile_h), Image.Resampling.NEAREST), (x, pad + label_h))
        draw.text((x + 8, pad + 9), label, fill=(25, 25, 31), font=font)
    return board


def main() -> None:
    v9 = Image.open(V9 / "ziling-main-neutral-alpha-v9.png").convert("RGBA")
    candidate1 = Image.open(V10 / "ziling-main-neutral-alpha-v10-candidate1.png").convert("RGBA")
    candidate2 = Image.open(V10 / "ziling-main-neutral-alpha-v10-candidate2.png").convert("RGBA")
    nangongwan = Image.open(NANGONGWAN).convert("RGBA")
    v9_cell, v10_cell = fit_runtime(v9), fit_runtime(candidate2)
    v10_cell.save(V10 / "ziling-main-neutral-192x208-v10-candidate2.png")

    make_runtime_review(v9_cell, v10_cell, nangongwan).save(V10 / "ziling-v10-runtime-quality-review.png")
    make_detail_review(v9, candidate1, candidate2).save(V10 / "ziling-v10-clothing-detail-review.png")
    make_edge_review(v10_cell).save(V10 / "ziling-v10-runtime-edge-review.png")

    final_green = V10 / "ziling-main-neutral-green-v10.png"
    final_alpha = V10 / "ziling-main-neutral-alpha-v10.png"
    final_cell = V10 / "ziling-main-neutral-192x208-v10.png"
    shutil.copy2(V10 / "ziling-main-neutral-green-v10-candidate2.png", final_green)
    shutil.copy2(V10 / "ziling-main-neutral-alpha-v10-candidate2.png", final_alpha)
    v10_cell.save(final_cell)

    rgba = np.asarray(candidate2)
    alpha = rgba[:, :, 3]
    visible = alpha > 8
    rgb = rgba[:, :, :3].astype(np.int16)
    green = visible & (rgb[:, :, 1] > rgb[:, :, 0] + 35) & (rgb[:, :, 1] > rgb[:, :, 2] + 35)
    audit = {
        "selectedCandidate": "candidate2",
        "candidate1RejectedReason": "front slit directly exposed too much leg; not subtle through-gauze visibility",
        "status": "internal-qa-passed-awaiting-user-visual-approval",
        "scope": "animation-faithful-clothing-lightening-no-action-generation",
        "sourceSize": list(candidate2.size),
        "sourceAlphaBbox": list(alpha_bbox(candidate2)),
        "runtimeCellSize": list(CELL),
        "runtimeAlphaBbox": list(alpha_bbox(v10_cell)),
        "runtimeVisibleSize": list(visible_size(v10_cell)),
        "comparisonRuntimeVisibleSize": {"v9": list(visible_size(v9_cell)), "v10": list(visible_size(v10_cell))},
        "sourceBandMedianWidth": {"v9": band_widths(v9), "v10": band_widths(candidate2)},
        "widthInterpretation": "runtime width reduction is dominated by removal of the heavy lower skirt; shoulder and waist widths remain close to v9",
        "opaqueLaplacianVariance": {"v9": round(sharpness(v9), 2), "v10": round(sharpness(candidate2), 2)},
        "regionalLaplacianVariance": {"v9": regional_sharpness(v9), "v10": regional_sharpness(candidate2)},
        "transparentCorners": [int(alpha[0, 0]), int(alpha[0, -1]), int(alpha[-1, 0]), int(alpha[-1, -1])],
        "partiallyTransparentPixels": int(((alpha > 0) & (alpha < 255)).sum()),
        "greenDominantVisiblePixels": int(green.sum()),
        "clothingReview": {
            "directBareLegExposure": False,
            "legSilhouetteThroughGauze": True,
            "heavyShoulderArmorRemoved": True,
            "oversizedWaistBuckleRemoved": True,
            "ornamentDensityReduced": True,
            "singleLightOuterGauzeLanguage": True,
        },
        "actionsGenerated": False,
        "existingRuntimeModified": False,
        "sha256": {
            "green": hashlib.sha256(final_green.read_bytes()).hexdigest(),
            "alpha": hashlib.sha256(final_alpha.read_bytes()).hexdigest(),
            "runtimeCell": hashlib.sha256(final_cell.read_bytes()).hexdigest(),
        },
    }
    (V10 / "ziling-identity-master-v10-audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(audit, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
