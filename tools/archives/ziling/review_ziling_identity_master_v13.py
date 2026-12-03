from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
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
    cell.alpha_composite(subject, ((CELL[0] - width) // 2, 4))
    return cell


def composite(image: Image.Image, color=(246, 246, 248)) -> Image.Image:
    result = Image.new("RGB", image.size, color)
    result.paste(image, mask=image.getchannel("A"))
    return result


def make_face_board(items: list[tuple[str, Image.Image]], out: Path) -> None:
    tile_w, tile_h, label_h, pad = 780, 720, 60, 20
    board = Image.new("RGB", (pad + len(items) * (tile_w + pad), tile_h + label_h + pad * 2), (230, 230, 234))
    draw = ImageDraw.Draw(board)
    for index, (label, image) in enumerate(items):
        crop = image.crop((420, 175, 785, 540))
        view = composite(crop)
        view = view.resize((720, 720), Image.Resampling.LANCZOS)
        x = pad + index * (tile_w + pad)
        board.paste(view, (x + 30, pad + label_h))
        draw.text((x + 20, pad + 10), label, fill=(25, 25, 30), font=font(24))
    board.save(out)


def make_runtime_board(items: list[tuple[str, Image.Image]], out: Path) -> None:
    tile_w, tile_h, label_h, pad, scale = 960, 1040, 58, 24, 5
    board = Image.new("RGB", (pad + len(items) * (tile_w + pad), tile_h + label_h + pad * 2), (230, 230, 234))
    draw = ImageDraw.Draw(board)
    for index, (label, image) in enumerate(items):
        cell = fit_runtime(image)
        x = pad + index * (tile_w + pad)
        board.paste(composite(cell).resize((CELL[0] * scale, CELL[1] * scale), Image.Resampling.NEAREST), (x, pad + label_h))
        draw.text((x + 12, pad + 10), label, fill=(25, 25, 30), font=font(24))
        cell.save(out.parent / f"{out.stem}-{index + 1}-192x208.png")
    board.save(out)


def main() -> None:
    v11 = Image.open(ASSET / "identity-master-v11" / "ziling-main-neutral-alpha-v11.png").convert("RGBA")
    v12 = Image.open(ASSET / "identity-master-v12" / "ziling-main-neutral-alpha-v12.png").convert("RGBA")
    v13 = Image.open(ASSET / "identity-master-v13" / "ziling-main-neutral-alpha-v13-candidate1.png").convert("RGBA").crop((0, 0, 1205, 1305))
    items = [("v11：原本略尖", v11), ("v12：错误地更尖", v12), ("v13 候选1：圆钝修正", v13)]
    out_dir = ASSET / "identity-master-v13"
    make_face_board(items, out_dir / "ziling-v13-face-shape-review.png")
    make_runtime_board(items, out_dir / "ziling-v13-runtime-review.png")


if __name__ == "__main__":
    main()
