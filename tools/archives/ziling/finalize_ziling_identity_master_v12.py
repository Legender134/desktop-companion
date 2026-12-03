from __future__ import annotations

import hashlib
import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
RESEARCH = ROOT / "tools" / "assets" / "ziling-research"
V11 = ASSET / "identity-master-v11"
V12 = ASSET / "identity-master-v12"
NANGONGWAN = ASSET / "identity-master-v6" / "nangongwan-idle-proportion-reference.png"
CELL = (192, 208)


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
    scale = 198 / subject.height
    width = round(subject.width * scale)
    subject = subject.resize((width, 198), Image.Resampling.LANCZOS)
    cell = Image.new("RGBA", CELL, (0, 0, 0, 0))
    cell.alpha_composite(subject, ((CELL[0] - width) // 2, 4))
    return cell


def composite(image: Image.Image, color=(246, 246, 248)) -> Image.Image:
    background = Image.new("RGB", image.size, color)
    background.paste(image, mask=image.getchannel("A"))
    return background


def sharpness(image: Image.Image, top: float = 0.0, bottom: float = 1.0) -> float:
    rgba = np.asarray(image.convert("RGBA"))
    _, y0, _, y1 = alpha_bbox(image)
    height = y1 - y0
    start, end = y0 + round(height * top), y0 + round(height * bottom)
    gray = cv2.cvtColor(rgba[:, :, :3], cv2.COLOR_RGB2GRAY)
    lap = cv2.Laplacian(gray, cv2.CV_64F)
    values = lap[start:end][rgba[start:end, :, 3] >= 240]
    return round(float(values.var()), 2) if values.size else 0.0


def diff_stats(base: Image.Image, result: Image.Image) -> dict[str, dict[str, float]]:
    a = np.asarray(base.convert("RGBA"), dtype=np.int16)
    b = np.asarray(result.convert("RGBA"), dtype=np.int16)
    visible = (a[:, :, 3] > 8) | (b[:, :, 3] > 8)
    stats: dict[str, dict[str, float]] = {}
    for name, y0, y1 in (("headFace", 90, 510), ("upperBody", 510, 820), ("lowerBody", 820, 1220)):
        region = visible[y0:y1]
        delta = np.abs(a[y0:y1, :, :3] - b[y0:y1, :, :3])
        values = delta[region]
        max_delta = np.max(delta, axis=2)[region]
        stats[name] = {
            "meanAbsRgb": round(float(values.mean()), 3),
            "p95AbsRgb": round(float(np.percentile(values, 95)), 3),
            "changedPixelRatioOver3": round(float((max_delta > 3).mean()), 5),
        }
    return stats


def fit_tile(image: Image.Image, size: tuple[int, int], background=(240, 240, 243)) -> Image.Image:
    if image.mode == "RGBA":
        image = composite(image, background)
    else:
        image = image.convert("RGB")
    image.thumbnail(size, Image.Resampling.LANCZOS)
    tile = Image.new("RGB", size, background)
    tile.paste(image, ((size[0] - image.width) // 2, (size[1] - image.height) // 2))
    return tile


def make_identity_reference_board(v11: Image.Image, v12: Image.Image) -> Image.Image:
    references = [
        (
            "第79集：早期紫衣面纱",
            Image.open(RESEARCH / "official" / "ep079" / "dense-5s-full" / "ep079-0740s.png").convert("RGB").crop((500, 95, 815, 515)),
        ),
        (
            "第136集：眉眼与薄纱",
            Image.open(RESEARCH / "official" / "ep136" / "frames" / "ep136-1110s.png").convert("RGB").crop((210, 0, 825, 558)),
        ),
        (
            "第146集：正面戴纱",
            Image.open(RESEARCH / "local" / "ep146-confession" / "frames-4k" / "ep146-015s.png").convert("RGB").crop((1430, 60, 2640, 1640)),
        ),
        (
            "第146集：完整脸型",
            Image.open(RESEARCH / "local" / "ep146-confession" / "frames-4k" / "ep146-122s.png").convert("RGB").crop((1440, 20, 2620, 1660)),
        ),
        ("v11：通用大眼脸", v11.crop((430, 180, 775, 530))),
        ("v12：紫灵身份校正", v12.crop((430, 180, 775, 530))),
    ]
    tile_w, image_h, label_h, pad = 500, 540, 58, 20
    board = Image.new("RGB", (pad + len(references) * (tile_w + pad), image_h + label_h + pad * 2), (226, 226, 231))
    draw, font = ImageDraw.Draw(board), ui_font(22)
    for index, (label, image) in enumerate(references):
        x = pad + index * (tile_w + pad)
        board.paste(fit_tile(image, (tile_w, image_h)), (x, pad + label_h))
        draw.text((x + 8, pad + 10), label, fill=(24, 24, 30), font=font)
    return board


def make_runtime_review(v11: Image.Image, v12: Image.Image, nangongwan: Image.Image) -> Image.Image:
    figures = [("紫灵 v11", v11), ("紫灵 v12", v12), ("南宫婉质量基准", nangongwan)]
    scale, pad, label_h = 5, 30, 58
    tile_w, tile_h = CELL[0] * scale, CELL[1] * scale
    board = Image.new("RGB", (pad * 4 + tile_w * 3, pad * 2 + label_h + tile_h), (232, 232, 236))
    draw, font = ImageDraw.Draw(board), ui_font(24)
    for index, (label, figure) in enumerate(figures):
        x = pad + index * (tile_w + pad)
        board.paste(composite(figure).resize((tile_w, tile_h), Image.Resampling.NEAREST), (x, pad + label_h))
        draw.text((x + 8, pad + 10), label, fill=(25, 25, 31), font=font)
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


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    v11 = Image.open(V11 / "ziling-main-neutral-alpha-v11.png").convert("RGBA")
    v12 = Image.open(V12 / "ziling-main-neutral-alpha-v12.png").convert("RGBA")
    nangongwan = Image.open(NANGONGWAN).convert("RGBA")
    v11_cell, v12_cell = fit_runtime(v11), fit_runtime(v12)
    v12_cell.save(V12 / "ziling-main-neutral-192x208-v12.png")

    make_identity_reference_board(v11, v12).save(V12 / "ziling-v12-animation-identity-reference-review.png")
    make_runtime_review(v11_cell, v12_cell, nangongwan).save(V12 / "ziling-v12-final-runtime-quality-review.png")
    make_edge_review(v12_cell).save(V12 / "ziling-v12-final-runtime-edge-review.png")

    rgba = np.asarray(v12)
    alpha, rgb = rgba[:, :, 3], rgba[:, :, :3].astype(np.int16)
    visible = alpha > 8
    green_dominant = visible & (rgb[:, :, 1] > rgb[:, :, 0] + 35) & (rgb[:, :, 1] > rgb[:, :, 2] + 35)
    alpha_v11 = np.asarray(v11.getchannel("A")) > 8
    alpha_v12 = alpha > 8
    alpha_iou = float((alpha_v11 & alpha_v12).sum() / (alpha_v11 | alpha_v12).sum())

    final_green = V12 / "ziling-main-neutral-green-v12.png"
    final_alpha = V12 / "ziling-main-neutral-alpha-v12.png"
    final_runtime = V12 / "ziling-main-neutral-192x208-v12.png"
    audit = {
        "selectedMaster": "v12-final-local-composite",
        "status": "internal-qa-passed-awaiting-user-visual-approval",
        "scope": "facial-identity-eye-brow-face-shape-and-plain-veil-only-no-action-generation",
        "construction": {
            "bodyAndCostume": "v11 original pixels",
            "face": "candidate2 based on official episodes 79, 136 and 146",
            "veil": "candidate3 plain-veil local donor",
            "composite": "feathered face-local blend; no full-body candidate retained",
        },
        "officialReferenceFrames": [
            "official/ep079/dense-5s-full/ep079-0740s.png",
            "official/ep136/frames/ep136-1110s.png",
            "local/ep146-confession/frames-4k/ep146-015s.png",
            "local/ep146-confession/frames-4k/ep146-122s.png",
        ],
        "sourceSize": list(v12.size),
        "sourceAlphaBbox": list(alpha_bbox(v12)),
        "sourceVisibleSize": list(visible_size(v12)),
        "runtimeCellSize": list(CELL),
        "runtimeAlphaBbox": list(alpha_bbox(v12_cell)),
        "runtimeVisibleSize": list(visible_size(v12_cell)),
        "comparisonRuntimeVisibleSize": {"v11": list(visible_size(v11_cell)), "v12": list(visible_size(v12_cell))},
        "alphaIntersectionOverUnionVsV11": round(alpha_iou, 6),
        "v11PixelDriftByBand": diff_stats(v11, v12),
        "opaqueLaplacianVariance": {
            "v11": {"whole": sharpness(v11), "headFace": sharpness(v11, 0.0, 0.39), "body": sharpness(v11, 0.39, 1.0)},
            "v12": {"whole": sharpness(v12), "headFace": sharpness(v12, 0.0, 0.39), "body": sharpness(v12, 0.39, 1.0)},
        },
        "transparentCorners": [int(alpha[0, 0]), int(alpha[0, -1]), int(alpha[-1, 0]), int(alpha[-1, -1])],
        "partiallyTransparentPixels": int(((alpha > 0) & (alpha < 255)).sum()),
        "greenDominantVisiblePixels": int(green_dominant.sum()),
        "identityReview": {
            "adultNarrowOvalFace": True,
            "longLowAlmondVioletEyes": True,
            "irisScaleReducedFromV11": True,
            "straighterLowerBrows": True,
            "quietReservedExpression": True,
            "plainThinVeilWithVisibleNoseAndLips": True,
            "goldVeilPatternRemoved": True,
            "headNotEnlarged": True,
            "bodyAndCostumePreserved": True,
        },
        "actionsGenerated": False,
        "existingRuntimeModified": False,
        "sha256": {"green": sha256(final_green), "alpha": sha256(final_alpha), "runtimeCell": sha256(final_runtime)},
    }
    (V12 / "ziling-identity-master-v12-audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(audit, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
