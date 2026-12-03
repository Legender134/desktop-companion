from __future__ import annotations

import hashlib
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
VERSION = "v15"
V14 = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "identity-master-v15"
CELL = (192, 208)


def font(size: int):
    path = Path(r"C:\Windows\Fonts\msyh.ttc")
    return ImageFont.truetype(str(path), size) if path.exists() else ImageFont.load_default()


def bbox(image: Image.Image) -> tuple[int, int, int, int]:
    result = image.getchannel("A").getbbox()
    if result is None:
        raise ValueError("empty alpha image")
    return result


def fit_runtime(image: Image.Image) -> Image.Image:
    subject = image.crop(bbox(image))
    scale = 198 / subject.height
    width = round(subject.width * scale)
    subject = subject.resize((width, 198), Image.Resampling.LANCZOS)
    cell = Image.new("RGBA", CELL, (0, 0, 0, 0))
    cell.alpha_composite(subject, ((CELL[0] - width) // 2, 4))
    return cell


def composite(image: Image.Image, color=(238, 238, 242)) -> Image.Image:
    result = Image.new("RGB", image.size, color)
    result.paste(image, mask=image.getchannel("A"))
    return result


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    alpha_path = V14 / f"ziling-main-neutral-alpha-{VERSION}.png"
    image = Image.open(alpha_path).convert("RGBA")
    runtime = fit_runtime(image)
    runtime_path = V14 / f"ziling-main-neutral-192x208-{VERSION}.png"
    runtime.save(runtime_path)

    scale = 5
    preview = runtime.resize((CELL[0] * scale, CELL[1] * scale), Image.Resampling.NEAREST)
    board = Image.new("RGB", (CELL[0] * scale + 80, CELL[1] * scale + 120), (220, 220, 226))
    board.paste(composite(preview), (40, 80))
    draw = ImageDraw.Draw(board)
    draw.text((40, 24), "紫灵 v15：192×208 真实运行尺寸（5倍近邻预览）", fill=(24, 24, 30), font=font(24))
    review_path = V14 / f"ziling-{VERSION}-runtime-review.png"
    board.save(review_path)

    source_box = bbox(image)
    runtime_box = bbox(runtime)
    alpha = image.getchannel("A")
    corners = [alpha.getpixel((0, 0)), alpha.getpixel((image.width - 1, 0)), alpha.getpixel((0, image.height - 1)), alpha.getpixel((image.width - 1, image.height - 1))]
    audit = {
        "status": "candidate-awaiting-visual-review",
        "identitySource": "animation ep79 ep136 ep146 calibrated unveiled and veiled portraits",
        "sourceSize": list(image.size),
        "sourceAlphaBbox": list(source_box),
        "runtimeCellSize": list(CELL),
        "runtimeAlphaBbox": list(runtime_box),
        "runtimeVisibleSize": [runtime_box[2] - runtime_box[0], runtime_box[3] - runtime_box[1]],
        "cornerAlpha": corners,
        "actionsGenerated": False,
        "existingRuntimeModified": False,
        "sha256": {
            "checkerSource": sha256(V14 / "ziling-main-neutral-checker-v15.png"),
            "alpha": sha256(alpha_path),
            "runtime": sha256(runtime_path),
        },
    }
    (V14 / f"ziling-identity-master-{VERSION}-audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(audit, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
