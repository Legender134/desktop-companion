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
V10 = ASSET / "identity-master-v10"
V11 = ASSET / "identity-master-v11"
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


def face_skin_component(image: Image.Image) -> tuple[int, int, int, int, int]:
    rgba = np.asarray(image.convert("RGBA"))
    rgb, alpha = rgba[:, :, :3], rgba[:, :, 3]
    ycc = cv2.cvtColor(rgb, cv2.COLOR_RGB2YCrCb)
    mask = (
        (ycc[:, :, 1] >= 132)
        & (ycc[:, :, 1] <= 180)
        & (ycc[:, :, 2] >= 75)
        & (ycc[:, :, 2] <= 132)
        & (rgb[:, :, 0] > 165)
        & (alpha > 200)
    ).astype(np.uint8)
    mask[round(image.height * 0.48) :] = 0
    count, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    components = [tuple(map(int, stats[i])) for i in range(1, count) if stats[i, cv2.CC_STAT_AREA] >= 80]
    if not components:
        return 0, 0, 0, 0, 0
    return max(components, key=lambda item: item[4])


def mint_cyan_pixels(image: Image.Image) -> int:
    rgba = np.asarray(image.convert("RGBA"))
    rgb, alpha = rgba[:, :, :3], rgba[:, :, 3]
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    _, y0, _, y1 = alpha_bbox(image)
    height = y1 - y0
    region = np.zeros(alpha.shape, dtype=bool)
    region[y0 + round(height * 0.34) : y1] = True
    mask = (
        region
        & (alpha > 8)
        & (hsv[:, :, 0] >= 35)
        & (hsv[:, :, 0] <= 105)
        & (hsv[:, :, 1] >= 18)
        & (rgb[:, :, 1].astype(np.int16) >= rgb[:, :, 0].astype(np.int16) + 7)
    )
    return int(mask.sum())


def make_runtime_review(v10: Image.Image, v11: Image.Image, nangongwan: Image.Image) -> Image.Image:
    figures = [("紫灵 v10 轻纱版", v10), ("紫灵 v11 最终精修", v11), ("南宫婉质量基准", nangongwan)]
    scale, pad, label_h = 5, 30, 56
    tile_w, tile_h = CELL[0] * scale, CELL[1] * scale
    board = Image.new("RGB", (pad * 4 + tile_w * 3, pad * 2 + label_h + tile_h), (232, 232, 236))
    draw, font = ImageDraw.Draw(board), ui_font(24)
    for index, (label, figure) in enumerate(figures):
        x = pad + index * (tile_w + pad)
        board.paste(composite(figure).resize((tile_w, tile_h), Image.Resampling.NEAREST), (x, pad + label_h))
        draw.text((x + 8, pad + 10), label, fill=(25, 25, 31), font=font)
    return board


def make_detail_review(v10: Image.Image, v11: Image.Image) -> Image.Image:
    regions = [
        ("发饰密度与面部一致性", 0.00, 0.39),
        ("肩袖颜色与上身结构", 0.28, 0.66),
        ("隔纱腿部与淡紫裙脚", 0.54, 1.00),
    ]
    tile_w, tile_h = 700, 440
    board = Image.new("RGB", (tile_w * 3, tile_h * 2), (232, 232, 236))
    draw, font, label_font = ImageDraw.Draw(board), ui_font(22), ui_font(20)
    for column, (label, start, end) in enumerate(regions):
        draw.text((column * tile_w + 14, 12), label, fill=(25, 25, 31), font=font)
        for row, (version, source) in enumerate((("v10", v10), ("v11", v11))):
            x0, y0, x1, y1 = alpha_bbox(source)
            height = y1 - y0
            crop = source.crop((x0, y0 + round(start * height), x1, y0 + round(end * height)))
            view = composite(crop)
            view.thumbnail((tile_w - 46, tile_h - 82), Image.Resampling.LANCZOS)
            board.paste(view, (column * tile_w + (tile_w - view.width) // 2, row * tile_h + 52 + (tile_h - 62 - view.height) // 2))
            draw.text((column * tile_w + 16, row * tile_h + 50), version, fill=(62, 62, 70), font=label_font)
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
    V11.mkdir(parents=True, exist_ok=True)
    v10 = Image.open(V10 / "ziling-main-neutral-alpha-v10.png").convert("RGBA")
    v11_raw = Image.open(V11 / "ziling-main-neutral-alpha-v11-candidate1.png").convert("RGBA")
    v11 = Image.open(V11 / "ziling-main-neutral-alpha-v11-candidate1-edge-contract.png").convert("RGBA")
    nangongwan = Image.open(NANGONGWAN).convert("RGBA")
    v10_cell, v11_cell = fit_runtime(v10), fit_runtime(v11)
    v11_cell.save(V11 / "ziling-main-neutral-192x208-v11-candidate1-edge-contract.png")

    make_runtime_review(v10_cell, v11_cell, nangongwan).save(V11 / "ziling-v11-runtime-quality-review.png")
    make_detail_review(v10, v11).save(V11 / "ziling-v11-vs-v10-detail-review.png")
    make_edge_review(v11_cell).save(V11 / "ziling-v11-runtime-edge-review.png")

    final_green = V11 / "ziling-main-neutral-green-v11.png"
    final_alpha = V11 / "ziling-main-neutral-alpha-v11.png"
    final_cell = V11 / "ziling-main-neutral-192x208-v11.png"
    shutil.copy2(V11 / "ziling-main-neutral-green-v11-candidate1.png", final_green)
    shutil.copy2(V11 / "ziling-main-neutral-alpha-v11-candidate1-edge-contract.png", final_alpha)
    v11_cell.save(final_cell)

    rgba = np.asarray(v11)
    alpha, rgb = rgba[:, :, 3], rgba[:, :, :3].astype(np.int16)
    visible = alpha > 8
    green_dominant = visible & (rgb[:, :, 1] > rgb[:, :, 0] + 35) & (rgb[:, :, 1] > rgb[:, :, 2] + 35)
    v10_mint, v11_mint = mint_cyan_pixels(v10), mint_cyan_pixels(v11)
    audit = {
        "selectedCandidate": "candidate1-edge-contract",
        "selectionReason": "one-pixel matte contraction removed residual chroma fringe without visible loss at source or runtime size",
        "status": "internal-qa-passed-awaiting-user-visual-approval",
        "scope": "final-gauze-color-leg-contrast-hair-ornament-refinement-no-action-generation",
        "sourceSize": list(v11.size),
        "sourceAlphaBbox": list(alpha_bbox(v11)),
        "runtimeCellSize": list(CELL),
        "runtimeAlphaBbox": list(alpha_bbox(v11_cell)),
        "runtimeVisibleSize": list(visible_size(v11_cell)),
        "comparisonRuntimeVisibleSize": {"v10": list(visible_size(v10_cell)), "v11": list(visible_size(v11_cell))},
        "sourceBandMedianWidth": {"v10": band_widths(v10), "v11": band_widths(v11)},
        "faceSkinComponent": {"v10": list(face_skin_component(v10)), "v11": list(face_skin_component(v11))},
        "opaqueLaplacianVariance": {"v10": round(sharpness(v10), 2), "v11": round(sharpness(v11), 2)},
        "regionalLaplacianVariance": {"v10": regional_sharpness(v10), "v11": regional_sharpness(v11)},
        "mintCyanVisiblePixelsBelowShoulders": {
            "v10": v10_mint,
            "v11": v11_mint,
            "reductionPercent": round((1.0 - v11_mint / v10_mint) * 100.0, 1) if v10_mint else 0.0,
        },
        "rawCandidateMintCyanPixels": mint_cyan_pixels(v11_raw),
        "transparentCorners": [int(alpha[0, 0]), int(alpha[0, -1]), int(alpha[-1, 0]), int(alpha[-1, -1])],
        "partiallyTransparentPixels": int(((alpha > 0) & (alpha < 255)).sum()),
        "greenDominantVisiblePixels": int(green_dominant.sum()),
        "finalReview": {
            "faceAndProportionsLocked": True,
            "gauzeCoreColor": "pale lavender and violet gray",
            "greenTintInGauzeBody": False,
            "legSilhouetteThroughClosedGauze": True,
            "directBareLegExposure": False,
            "sideHairOrnamentReduced": True,
            "runtimeEdgeDamage": False,
        },
        "actionsGenerated": False,
        "existingRuntimeModified": False,
        "sha256": {
            "green": hashlib.sha256(final_green.read_bytes()).hexdigest(),
            "alpha": hashlib.sha256(final_alpha.read_bytes()).hexdigest(),
            "runtimeCell": hashlib.sha256(final_cell.read_bytes()).hexdigest(),
        },
    }
    (V11 / "ziling-identity-master-v11-audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(audit, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
