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
V11 = ASSET / "identity-master-v11"
V12 = ASSET / "identity-master-v12"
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


def face_crop(image: Image.Image) -> Image.Image:
    x0, y0, x1, y1 = alpha_bbox(image)
    width, height = x1 - x0, y1 - y0
    left = x0 + round(width * 0.24)
    right = x1 - round(width * 0.24)
    top = y0 + round(height * 0.075)
    bottom = y0 + round(height * 0.38)
    return image.crop((left, top, right, bottom))


def make_runtime_review(v11: Image.Image, candidate1: Image.Image, candidate2: Image.Image, nangongwan: Image.Image) -> Image.Image:
    figures = [
        ("紫灵 v11", v11),
        ("v12 候选1", candidate1),
        ("v12 候选2", candidate2),
        ("南宫婉质量基准", nangongwan),
    ]
    scale, pad, label_h = 5, 30, 58
    tile_w, tile_h = CELL[0] * scale, CELL[1] * scale
    board = Image.new("RGB", (pad * 5 + tile_w * 4, pad * 2 + label_h + tile_h), (232, 232, 236))
    draw, font = ImageDraw.Draw(board), ui_font(24)
    for index, (label, figure) in enumerate(figures):
        x = pad + index * (tile_w + pad)
        board.paste(composite(figure).resize((tile_w, tile_h), Image.Resampling.NEAREST), (x, pad + label_h))
        draw.text((x + 8, pad + 10), label, fill=(25, 25, 31), font=font)
    return board


def make_face_review(v11: Image.Image, candidate1: Image.Image, candidate2: Image.Image) -> Image.Image:
    items = [
        ("v11：通用大眼脸", face_crop(v11)),
        ("候选1：略困倦", face_crop(candidate1)),
        ("候选2：睁眼微调", face_crop(candidate2)),
    ]
    tile_w, tile_h, label_h, pad = 900, 760, 70, 30
    board = Image.new("RGB", (tile_w * 3 + pad * 4, tile_h + label_h + pad * 2), (232, 232, 236))
    draw, font = ImageDraw.Draw(board), ui_font(26)
    for index, (label, crop) in enumerate(items):
        x = pad + index * (tile_w + pad)
        view = composite(crop)
        view.thumbnail((tile_w, tile_h), Image.Resampling.LANCZOS)
        board.paste(view, (x + (tile_w - view.width) // 2, pad + label_h + (tile_h - view.height) // 2))
        draw.text((x + 10, pad + 12), label, fill=(25, 25, 31), font=font)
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
    V12.mkdir(parents=True, exist_ok=True)
    v11 = Image.open(V11 / "ziling-main-neutral-alpha-v11.png").convert("RGBA")
    candidate1 = Image.open(V12 / "ziling-main-neutral-alpha-v12-candidate1.png").convert("RGBA")
    candidate2 = Image.open(V12 / "ziling-main-neutral-alpha-v12-candidate2.png").convert("RGBA")
    nangongwan = Image.open(NANGONGWAN).convert("RGBA")
    v11_cell, candidate1_cell, candidate2_cell = fit_runtime(v11), fit_runtime(candidate1), fit_runtime(candidate2)

    candidate1_cell_path = V12 / "ziling-main-neutral-192x208-v12-candidate1.png"
    candidate2_cell_path = V12 / "ziling-main-neutral-192x208-v12-candidate2.png"
    candidate1_cell.save(candidate1_cell_path)
    candidate2_cell.save(candidate2_cell_path)
    make_runtime_review(v11_cell, candidate1_cell, candidate2_cell, nangongwan).save(V12 / "ziling-v12-runtime-quality-review.png")
    make_face_review(v11, candidate1, candidate2).save(V12 / "ziling-v12-face-detail-review.png")
    make_edge_review(candidate2_cell).save(V12 / "ziling-v12-candidate2-runtime-edge-review.png")

    rgba = np.asarray(candidate2)
    alpha, rgb = rgba[:, :, 3], rgba[:, :, :3].astype(np.int16)
    visible = alpha > 8
    green_dominant = visible & (rgb[:, :, 1] > rgb[:, :, 0] + 35) & (rgb[:, :, 1] > rgb[:, :, 2] + 35)
    audit = {
        "candidate": "candidate2",
        "status": "internal-face-qa-pending",
        "scope": "facial-identity-and-veil-only-no-action-generation",
        "sourceSize": list(candidate2.size),
        "sourceAlphaBbox": list(alpha_bbox(candidate2)),
        "runtimeCellSize": list(CELL),
        "runtimeAlphaBbox": list(alpha_bbox(candidate2_cell)),
        "runtimeVisibleSize": list(visible_size(candidate2_cell)),
        "comparisonRuntimeVisibleSize": {
            "v11": list(visible_size(v11_cell)),
            "candidate1": list(visible_size(candidate1_cell)),
            "candidate2": list(visible_size(candidate2_cell)),
        },
        "sourceVisibleSize": {
            "v11": list(visible_size(v11)),
            "candidate1": list(visible_size(candidate1)),
            "candidate2": list(visible_size(candidate2)),
        },
        "opaqueLaplacianVariance": {
            "v11": round(sharpness(v11), 2),
            "candidate1": round(sharpness(candidate1), 2),
            "candidate2": round(sharpness(candidate2), 2),
        },
        "transparentCorners": [int(alpha[0, 0]), int(alpha[0, -1]), int(alpha[-1, 0]), int(alpha[-1, -1])],
        "partiallyTransparentPixels": int(((alpha > 0) & (alpha < 255)).sum()),
        "greenDominantVisiblePixels": int(green_dominant.sum()),
        "actionsGenerated": False,
        "existingRuntimeModified": False,
        "sha256": {
            "green": hashlib.sha256((V12 / "ziling-main-neutral-green-v12-candidate2.png").read_bytes()).hexdigest(),
            "alpha": hashlib.sha256((V12 / "ziling-main-neutral-alpha-v12-candidate2.png").read_bytes()).hexdigest(),
            "runtimeCell": hashlib.sha256(candidate2_cell_path.read_bytes()).hexdigest(),
        },
    }
    (V12 / "ziling-identity-master-v12-candidate2-audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(audit, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
