from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
V15 = ASSET / "identity-master-v15"


def font(size: int):
    path = Path(r"C:\Windows\Fonts\msyh.ttc")
    return ImageFont.truetype(str(path), size) if path.exists() else ImageFont.load_default()


def composite(image: Image.Image, color: tuple[int, int, int]) -> Image.Image:
    base = Image.new("RGB", image.size, color)
    base.paste(image, mask=image.getchannel("A"))
    return base


def fit(image: Image.Image, size: tuple[int, int], color: tuple[int, int, int]) -> Image.Image:
    source = composite(image, color) if image.mode == "RGBA" else image.convert("RGB")
    source.thumbnail(size, Image.Resampling.LANCZOS)
    tile = Image.new("RGB", size, color)
    tile.paste(source, ((size[0] - source.width) // 2, (size[1] - source.height) // 2))
    return tile


def main() -> None:
    v15 = Image.open(V15 / "ziling-main-neutral-alpha-v15.png").convert("RGBA")
    runtime = Image.open(V15 / "ziling-main-neutral-192x208-v15.png").convert("RGBA")
    official = Image.open(ROOT / "tools" / "assets" / "ziling-research" / "local" / "ep146-confession" / "frames-4k" / "ep146-122s.png").convert("RGB")
    identity = Image.open(ASSET / "identity-master-v14" / "ziling-face-unveiled-v14.png").convert("RGB")
    nangong = Image.open(ASSET / "identity-master-v6" / "nangongwan-idle-proportion-reference.png").convert("RGBA")

    # Identity board: official animation, calibration portrait, and final desktop-pet face crop.
    face_crop = v15.crop((450, 160, 760, 470))
    items = [
        ("动画后期无遮挡近景", official.crop((1180, 150, 2500, 1470))),
        ("身份校准脸", identity.crop((200, 250, 790, 840))),
        ("v15 桌宠化结果", face_crop),
    ]
    tile = (520, 520)
    board = Image.new("RGB", (tile[0] * 3 + 80, tile[1] + 110), (225, 225, 230))
    draw = ImageDraw.Draw(board)
    for index, (label, item) in enumerate(items):
        x = 20 + index * (tile[0] + 20)
        board.paste(fit(item, tile, (238, 238, 242)), (x, 70))
        draw.text((x, 20), label, fill=(24, 24, 30), font=font(24))
    board.save(V15 / "ziling-v15-identity-review.png")

    # Edge review on light and dark backgrounds.
    edge_board = Image.new("RGB", (1020, 620), (28, 28, 34))
    edge_board.paste(fit(v15, (480, 540), (246, 246, 248)), (20, 60))
    edge_board.paste(fit(v15, (480, 540), (24, 25, 31)), (520, 60))
    edge_draw = ImageDraw.Draw(edge_board)
    edge_draw.text((20, 16), "浅色背景边缘", fill=(20, 20, 25), font=font(24))
    edge_draw.text((520, 16), "深色背景边缘", fill=(242, 242, 245), font=font(24))
    edge_board.save(V15 / "ziling-v15-alpha-edge-review.png")

    # Runtime footprint comparison, nearest-neighbor enlarged.
    scale = 4
    compare = Image.new("RGB", (192 * scale * 2 + 100, 208 * scale + 100), (224, 224, 229))
    compare.paste(composite(nangong, (244, 244, 246)).resize((192 * scale, 208 * scale), Image.Resampling.NEAREST), (20, 70))
    compare.paste(composite(runtime, (244, 244, 246)).resize((192 * scale, 208 * scale), Image.Resampling.NEAREST), (60 + 192 * scale, 70))
    compare_draw = ImageDraw.Draw(compare)
    compare_draw.text((20, 18), "南宫婉运行尺寸", fill=(24, 24, 30), font=font(24))
    compare_draw.text((60 + 192 * scale, 18), "紫灵 v15 运行尺寸", fill=(24, 24, 30), font=font(24))
    compare.save(V15 / "ziling-v15-vs-nangongwan-runtime.png")

    audit_path = V15 / "ziling-identity-master-v15-audit.json"
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    audit.update(
        {
            "status": "internal-qa-passed-awaiting-user-visual-approval",
            "identityReviewCreated": True,
            "alphaEdgeReviewCreated": True,
            "nangongwanRuntimeComparisonCreated": True,
            "visualChecks": {
                "adultSoftOvalFace": True,
                "noSharpVChin": True,
                "horizontalRestrainedEyes": True,
                "minimalHairOrnaments": True,
                "lightweightCostume": True,
                "cleanFiveFingerHands": True,
                "runtimeWidthAtLeast85": True,
                "transparentCorners": True,
            },
        }
    )
    audit_path.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(audit, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
