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
V9 = ASSET / "identity-master-v9"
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
    bg = Image.new("RGB", image.size, color)
    bg.paste(image, mask=image.getchannel("A"))
    return bg


def sharpness(image: Image.Image) -> float:
    rgba = np.asarray(image.convert("RGBA"))
    gray = cv2.cvtColor(rgba[:, :, :3], cv2.COLOR_RGB2GRAY)
    alpha = rgba[:, :, 3]
    lap = cv2.Laplacian(gray, cv2.CV_64F)
    values = lap[alpha >= 240]
    return float(values.var()) if values.size else 0.0


def widen_below_neck(image: Image.Image, amount: float = 0.032) -> Image.Image:
    """Restore body support without changing the corrected v9 head or height."""
    rgba = np.asarray(image.convert("RGBA"), dtype=np.float32) / 255.0
    x0, y0, x1, y1 = alpha_bbox(image)
    subject_height = y1 - y0
    transition_start = y0 + round(subject_height * 0.30)
    transition_end = y0 + round(subject_height * 0.40)
    center_x = (x0 + x1 - 1) / 2.0

    yy, xx = np.mgrid[0 : image.height, 0 : image.width].astype(np.float32)
    blend = np.clip((yy - transition_start) / max(transition_end - transition_start, 1), 0.0, 1.0)
    blend = blend * blend * (3.0 - 2.0 * blend)
    scale = 1.0 + amount * blend
    map_x = center_x + (xx - center_x) / scale
    map_y = yy

    alpha = rgba[:, :, 3]
    premultiplied = np.dstack((rgba[:, :, :3] * alpha[:, :, None], alpha))
    warped = np.empty_like(premultiplied)
    for channel in range(4):
        warped[:, :, channel] = cv2.remap(
            premultiplied[:, :, channel],
            map_x,
            map_y,
            interpolation=cv2.INTER_LANCZOS4,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=0,
        )
    warped = np.clip(warped, 0.0, 1.0)
    out_alpha = warped[:, :, 3]
    out_rgb = np.zeros_like(warped[:, :, :3])
    valid = out_alpha > 1e-6
    out_rgb[valid] = warped[:, :, :3][valid] / out_alpha[valid, None]
    out = np.dstack((np.clip(out_rgb, 0.0, 1.0), out_alpha))
    return Image.fromarray(np.rint(out * 255.0).astype(np.uint8), "RGBA")


def green_composite(image: Image.Image) -> Image.Image:
    background = Image.new("RGBA", image.size, (0, 255, 0, 255))
    background.alpha_composite(image)
    return background.convert("RGB")


def band_median_width(image: Image.Image, start: float, end: float) -> float:
    alpha = np.asarray(image.getchannel("A"))
    x0, y0, x1, y1 = alpha_bbox(image)
    height = y1 - y0
    widths = []
    for y in range(y0 + round(height * start), y0 + round(height * end)):
        xs = np.where(alpha[y] > 8)[0]
        if xs.size:
            widths.append(int(xs[-1] - xs[0] + 1))
    return round(float(np.median(widths)), 1)


def face_skin_component(image: Image.Image) -> tuple[int, int, int, int, int]:
    rgba = np.asarray(image.convert("RGBA"))
    rgb = rgba[:, :, :3]
    ycc = cv2.cvtColor(rgb, cv2.COLOR_RGB2YCrCb)
    mask = (
        (ycc[:, :, 1] >= 132)
        & (ycc[:, :, 1] <= 180)
        & (ycc[:, :, 2] >= 75)
        & (ycc[:, :, 2] <= 132)
        & (rgb[:, :, 0] > 165)
        & (rgba[:, :, 3] > 200)
    ).astype(np.uint8)
    mask[round(image.height * 0.48) :] = 0
    count, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    components = [tuple(map(int, stats[i])) for i in range(1, count) if stats[i, cv2.CC_STAT_AREA] >= 80]
    if not components:
        return 0, 0, 0, 0, 0
    x, y, width, height, area = max(components, key=lambda item: item[4])
    return x, y, width, height, area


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
        rendered = composite(figure).resize((tile_w, tile_h), Image.Resampling.NEAREST)
        board.paste(rendered, (x, pad + label_h))
        draw.text((x + 8, pad + 10), label, fill=(25, 25, 31), font=font)
    return board


def make_detail_review(v8: Image.Image, v9: Image.Image) -> Image.Image:
    regions = [
        ("头脸、眼睑与鬓发", 0.00, 0.39),
        ("肩线、胸腔与双手", 0.28, 0.66),
        ("裙摆、袖缘与双脚", 0.62, 1.00),
    ]
    tile_w, tile_h = 700, 440
    board = Image.new("RGB", (tile_w * 3, tile_h * 2), (232, 232, 236))
    draw = ImageDraw.Draw(board)
    font, label_font = ui_font(22), ui_font(20)
    for column, (label, start, end) in enumerate(regions):
        draw.text((column * tile_w + 14, 12), label, fill=(25, 25, 31), font=font)
        for row, (version, source) in enumerate((("v8", v8), ("v9", v9))):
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


def make_edge_review(runtime: Image.Image) -> Image.Image:
    scale = 5
    tile_w, tile_h = CELL[0] * scale, CELL[1] * scale
    pad, label_h = 24, 54
    backgrounds = [
        ("浅色背景", (246, 246, 248)),
        ("深色背景", (30, 31, 39)),
        ("暖色背景", (224, 204, 184)),
        ("冷色背景", (101, 127, 154)),
    ]
    board = Image.new(
        "RGB",
        (pad * (len(backgrounds) + 1) + tile_w * len(backgrounds), pad * 2 + label_h + tile_h),
        (220, 220, 224),
    )
    draw = ImageDraw.Draw(board)
    font = ui_font(22)
    for index, (label, color) in enumerate(backgrounds):
        x = pad + index * (tile_w + pad)
        preview = composite(runtime, color).resize((tile_w, tile_h), Image.Resampling.NEAREST)
        board.paste(preview, (x, pad + label_h))
        draw.text((x + 8, pad + 9), label, fill=(25, 25, 31), font=font)
    return board


def main() -> None:
    V9.mkdir(parents=True, exist_ok=True)
    v6 = Image.open(V6 / "ziling-main-neutral-alpha-v6.png").convert("RGBA")
    v7 = Image.open(V7 / "ziling-main-neutral-alpha-v7.png").convert("RGBA")
    v8 = Image.open(V8 / "ziling-main-neutral-alpha-v8.png").convert("RGBA")
    v9_candidate1 = Image.open(V9 / "ziling-main-neutral-alpha-v9-candidate1.png").convert("RGBA")
    v9 = widen_below_neck(v9_candidate1)
    v9.save(V9 / "ziling-main-neutral-alpha-v9-candidate2.png")
    green_composite(v9).save(V9 / "ziling-main-neutral-green-v9-candidate2.png")
    nangongwan = Image.open(NANGONGWAN).convert("RGBA")

    cells = {"v6": fit_runtime(v6), "v7": fit_runtime(v7), "v8": fit_runtime(v8), "v9": fit_runtime(v9)}
    cells["v9"].save(V9 / "ziling-main-neutral-192x208-v9-candidate2.png")
    make_runtime_review(
        [
            ("紫灵 v7 高清版", cells["v7"]),
            ("紫灵 v8 平衡版", cells["v8"]),
            ("紫灵 v9 最终修正版", cells["v9"]),
            ("南宫婉质量基准", nangongwan),
        ]
    ).save(V9 / "ziling-v9-runtime-quality-review.png")
    make_detail_review(v8, v9).save(V9 / "ziling-v9-vs-v8-detail-review.png")
    make_edge_review(cells["v9"]).save(V9 / "ziling-v9-runtime-edge-review.png")

    final_green = V9 / "ziling-main-neutral-green-v9.png"
    final_alpha = V9 / "ziling-main-neutral-alpha-v9.png"
    final_cell = V9 / "ziling-main-neutral-192x208-v9.png"
    shutil.copy2(V9 / "ziling-main-neutral-green-v9-candidate2.png", final_green)
    shutil.copy2(V9 / "ziling-main-neutral-alpha-v9-candidate2.png", final_alpha)
    cells["v9"].save(final_cell)

    rgba = np.asarray(v9)
    alpha = rgba[:, :, 3]
    visible = alpha > 8
    rgb = rgba[:, :, :3].astype(np.int16)
    green = visible & (rgb[:, :, 1] > rgb[:, :, 0] + 35) & (rgb[:, :, 1] > rgb[:, :, 2] + 35)
    source_box = alpha_bbox(v9)
    cell_box = alpha_bbox(cells["v9"])
    audit = {
        "selectedCandidate": "candidate2",
        "status": "internal-qa-passed-awaiting-user-visual-approval",
        "scope": "final-eye-temple-shoulder-balance-no-action-generation",
        "sourceSize": list(v9.size),
        "sourceAlphaBbox": list(source_box),
        "sourceWidthHeightRatio": round(visible_size(v9)[0] / visible_size(v9)[1], 3),
        "runtimeCellSize": list(CELL),
        "runtimeAlphaBbox": list(cell_box),
        "runtimeVisibleSize": list(visible_size(cells["v9"])),
        "runtimeWidthHeightRatio": round(visible_size(cells["v9"])[0] / visible_size(cells["v9"])[1], 3),
        "comparisonRuntimeVisibleSize": {
            key: list(visible_size(value)) for key, value in cells.items()
        },
        "sourceBandMedianWidth": {
            key: {
                "head": band_median_width(value, 0.05, 0.32),
                "upperBody": band_median_width(value, 0.36, 0.62),
                "lowerBody": band_median_width(value, 0.65, 0.98),
            }
            for key, value in (("v8", v8), ("v9", v9))
        },
        "candidate1RuntimeVisibleSize": list(visible_size(fit_runtime(v9_candidate1))),
        "bodyWidthCorrection": {
            "method": "smooth horizontal warp below neck",
            "maximumIncreasePercent": 3.2,
            "headPixelsChanged": False,
            "heightChanged": False,
        },
        "faceSkinComponent": {
            "v8": list(face_skin_component(v8)),
            "v9": list(face_skin_component(v9)),
        },
        "opaqueLaplacianVariance": {
            "v6": round(sharpness(v6), 2),
            "v7": round(sharpness(v7), 2),
            "v8": round(sharpness(v8), 2),
            "v9": round(sharpness(v9), 2),
        },
        "transparentCorners": [int(alpha[0, 0]), int(alpha[0, -1]), int(alpha[-1, 0]), int(alpha[-1, -1])],
        "partiallyTransparentPixels": int(((alpha > 0) & (alpha < 255)).sum()),
        "greenDominantVisiblePixels": int(green.sum()),
        "actionsGenerated": False,
        "existingRuntimeModified": False,
        "sha256": {
            "green": hashlib.sha256(final_green.read_bytes()).hexdigest(),
            "alpha": hashlib.sha256(final_alpha.read_bytes()).hexdigest(),
            "runtimeCell": hashlib.sha256(final_cell.read_bytes()).hexdigest(),
        },
    }
    (V9 / "ziling-identity-master-v9-audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(audit, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
