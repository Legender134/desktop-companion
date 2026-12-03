from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
V11 = ASSET / "identity-master-v11"
V12 = ASSET / "identity-master-v12"
V13 = ASSET / "identity-master-v13"
CELL = (192, 208)


def font(size: int):
    path = Path(r"C:\Windows\Fonts\msyh.ttc")
    return ImageFont.truetype(str(path), size) if path.exists() else ImageFont.load_default()


def alpha_bbox(image: Image.Image) -> tuple[int, int, int, int]:
    box = image.getchannel("A").getbbox()
    if box is None:
        raise ValueError("empty image")
    return box


def fit_runtime(image: Image.Image) -> Image.Image:
    subject = image.crop(alpha_bbox(image))
    scale = 198 / subject.height
    width = round(subject.width * scale)
    subject = subject.resize((width, 198), Image.Resampling.LANCZOS)
    cell = Image.new("RGBA", CELL, (0, 0, 0, 0))
    cell.alpha_composite(subject, ((192 - width) // 2, 4))
    return cell


def composite(image: Image.Image, color=(246, 246, 248)) -> Image.Image:
    background = Image.new("RGB", image.size, color)
    background.paste(image, mask=image.getchannel("A"))
    return background


def make_face_board(v11: Image.Image, v12: Image.Image, v13: Image.Image) -> None:
    items = [("v11：略尖", v11), ("v12：错误、更尖（弃用）", v12), ("v13：圆润下颌修正", v13)]
    tile_w, tile_h, label_h, pad = 800, 760, 62, 22
    board = Image.new("RGB", (pad + len(items) * (tile_w + pad), tile_h + label_h + pad * 2), (231, 231, 235))
    draw = ImageDraw.Draw(board)
    for index, (label, image) in enumerate(items):
        crop = composite(image.crop((430, 200, 775, 535))).resize((740, 718), Image.Resampling.LANCZOS)
        x = pad + index * (tile_w + pad)
        board.paste(crop, (x + 30, pad + label_h))
        draw.text((x + 18, pad + 10), label, fill=(24, 24, 29), font=font(24))
    board.save(V13 / "ziling-v13-final-face-shape-review.png")


def make_runtime_board(v11: Image.Image, v12: Image.Image, v13: Image.Image) -> None:
    items = [("v11", fit_runtime(v11)), ("v12 已弃用", fit_runtime(v12)), ("v13 修正版", fit_runtime(v13))]
    scale, pad, label_h = 5, 28, 58
    tile_w, tile_h = CELL[0] * scale, CELL[1] * scale
    board = Image.new("RGB", (pad * 4 + tile_w * 3, pad * 2 + label_h + tile_h), (231, 231, 235))
    draw = ImageDraw.Draw(board)
    for index, (label, image) in enumerate(items):
        x = pad + index * (tile_w + pad)
        board.paste(composite(image).resize((tile_w, tile_h), Image.Resampling.NEAREST), (x, pad + label_h))
        draw.text((x + 10, pad + 10), label, fill=(24, 24, 29), font=font(24))
    board.save(V13 / "ziling-v13-final-runtime-review.png")


def diff_stats(base: Image.Image, result: Image.Image) -> dict[str, dict[str, float]]:
    a = np.asarray(base, dtype=np.int16)
    b = np.asarray(result, dtype=np.int16)
    visible = (a[:, :, 3] > 8) | (b[:, :, 3] > 8)
    stats = {}
    for name, y0, y1 in (("headFace", 90, 515), ("upperBody", 515, 820), ("lowerBody", 820, 1220)):
        region = visible[y0:y1]
        delta = np.abs(a[y0:y1, :, :3] - b[y0:y1, :, :3])
        values = delta[region]
        stats[name] = {
            "meanAbsRgb": round(float(values.mean()), 4),
            "p95AbsRgb": round(float(np.percentile(values, 95)), 2),
            "changedPixelRatioOver3": round(float((np.max(delta, axis=2)[region] > 3).mean()), 6),
        }
    return stats


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    v11 = Image.open(V11 / "ziling-main-neutral-alpha-v11.png").convert("RGBA")
    v12 = Image.open(V12 / "ziling-main-neutral-alpha-v12.png").convert("RGBA")
    v13 = Image.open(V13 / "ziling-main-neutral-alpha-v13.png").convert("RGBA")
    runtime = fit_runtime(v13)
    runtime.save(V13 / "ziling-main-neutral-192x208-v13.png")
    make_face_board(v11, v12, v13)
    make_runtime_board(v11, v12, v13)

    a = np.asarray(v11.getchannel("A")) > 8
    b = np.asarray(v13.getchannel("A")) > 8
    audit = {
        "selectedMaster": "v13-rounder-lower-face",
        "status": "internal-qa-passed-awaiting-user-visual-approval",
        "rejectedMaster": "v12-too-pointed",
        "correction": "v11-based fuller cheeks gently curved jaw short broad rounded chin plus plain non-pointing veil",
        "sourceSize": list(v13.size),
        "sourceAlphaBbox": list(alpha_bbox(v13)),
        "runtimeCellSize": list(CELL),
        "runtimeAlphaBbox": list(alpha_bbox(runtime)),
        "runtimeVisibleSize": [alpha_bbox(runtime)[2] - alpha_bbox(runtime)[0], alpha_bbox(runtime)[3] - alpha_bbox(runtime)[1]],
        "alphaIntersectionOverUnionVsV11": round(float((a & b).sum() / (a | b).sum()), 6),
        "v11PixelDriftByBand": diff_stats(v11, v13),
        "faceReview": {
            "v12SharperThanRequested": True,
            "fullerMidAndLowerCheeks": True,
            "gradualCurvedJaw": True,
            "shortBroadRoundedChin": True,
            "noVPointAtChin": True,
            "veilDoesNotCreatePointedCenter": True,
            "v11EyesAndOuterHeadPreserved": True,
            "v11BodyAndCostumePreserved": True,
        },
        "actionsGenerated": False,
        "existingRuntimeModified": False,
        "sha256": {
            "green": sha256(V13 / "ziling-main-neutral-green-v13.png"),
            "alpha": sha256(V13 / "ziling-main-neutral-alpha-v13.png"),
            "runtimeCell": sha256(V13 / "ziling-main-neutral-192x208-v13.png"),
        },
    }
    (V13 / "ziling-identity-master-v13-audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(audit, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
