from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[3]
CELL_SIZE = (192, 208)


def interpolate(first: Image.Image, second: Image.Image, work: Path, rife_root: Path) -> Image.Image:
    work.mkdir(parents=True, exist_ok=True)
    paths = [work / name for name in ("first-green.png", "second-green.png", "mid-green.png")]
    for frame, path in zip((first, second), paths):
        canvas = Image.new("RGBA", frame.size, (0, 255, 0, 255))
        canvas.alpha_composite(frame)
        canvas.convert("RGB").save(path)
    subprocess.run(
        [str(rife_root / "rife-ncnn-vulkan.exe"), "-m", str(rife_root / "rife-anime"),
         "-0", str(paths[0]), "-1", str(paths[1]), "-o", str(paths[2]), "-x"],
        check=True, capture_output=True, text=True,
    )
    with Image.open(paths[2]) as midpoint:
        rgba = midpoint.convert("RGBA")
    pixels = rgba.load()
    for y in range(rgba.height):
        for x in range(rgba.width):
            red, green, blue, _ = pixels[x, y]
            distance = max(red, 255 - green, blue)
            dominance = green - max(red, blue)
            key_like = distance <= 32 or dominance >= 24
            if not key_like or distance >= 220:
                alpha = 255
            elif distance <= 12:
                alpha = 0
            else:
                ratio = (distance - 12.0) / 208.0
                alpha = round(255.0 * ratio * ratio * (3.0 - 2.0 * ratio))
                if dominance > 0:
                    alpha = min(alpha, round(255.0 * (1.0 - min(1.0, dominance / max(1.0, 255.0 - max(red, blue))))))
            if alpha <= 2:
                pixels[x, y] = (0, 0, 0, 0)
            elif alpha < 252 and key_like:
                pixels[x, y] = (red, min(green, max(red, blue) - 1), blue, alpha)
            else:
                pixels[x, y] = (red, green, blue, alpha)
    return rgba


def _font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def _load(path: Path) -> Image.Image:
    image = Image.open(path).convert("RGBA")
    if image.size != CELL_SIZE:
        raise ValueError(f"{path}: expected {CELL_SIZE}, got {image.size}")
    return image


def _interpolate_pair(
    first: Image.Image,
    second: Image.Image,
    *,
    action: str,
    pair: str,
    work_root: Path,
    rife_root: Path,
) -> Image.Image:
    return interpolate(first, second, work_root / action / pair, rife_root)


def build_hand_salute(anchors: dict[str, Image.Image], work_root: Path, rife_root: Path) -> list[Image.Image]:
    base = [
        anchors["neutral"],
        anchors["salute-lift"],
        anchors["salute-joined"],
        anchors["salute-bow"],
    ]
    forward: list[Image.Image] = []
    for index, first in enumerate(base[:-1]):
        second = base[index + 1]
        forward.extend(
            [
                first,
                _interpolate_pair(
                    first,
                    second,
                    action="hand-salute",
                    pair=f"{index:02d}-mid",
                    work_root=work_root,
                    rife_root=rife_root,
                ),
            ]
        )
    forward.append(base[-1])
    return forward + [base[-1].copy()] + [frame.copy() for frame in reversed(forward[:-1])]


def build_veil_touch(anchors: dict[str, Image.Image], work_root: Path, rife_root: Path) -> list[Image.Image]:
    neutral = anchors["neutral"]
    touch = anchors["veil-touch"]
    middle = _interpolate_pair(
        neutral,
        touch,
        action="veil-touch",
        pair="00-mid",
        work_root=work_root,
        rife_root=rife_root,
    )
    return [neutral, middle, touch, touch.copy(), middle.copy(), neutral.copy()]


def _save_review(actions: dict[str, list[Image.Image]], output: Path) -> None:
    columns = max(len(frames) for frames in actions.values())
    scale = 2
    label_height = 38
    board = Image.new(
        "RGB",
        (columns * CELL_SIZE[0] * scale, len(actions) * (label_height + CELL_SIZE[1] * scale)),
        (28, 25, 34),
    )
    draw = ImageDraw.Draw(board)
    title_font = _font(22)
    index_font = _font(17)
    for row, (name, frames) in enumerate(actions.items()):
        top = row * (label_height + CELL_SIZE[1] * scale)
        draw.text((10, top + 7), name, fill=(245, 241, 249), font=title_font)
        for column, frame in enumerate(frames):
            x = column * CELL_SIZE[0] * scale
            checker = Image.new("RGB", (CELL_SIZE[0] * scale, CELL_SIZE[1] * scale), (231, 230, 235))
            frame_scaled = frame.resize(
                (CELL_SIZE[0] * scale, CELL_SIZE[1] * scale), Image.Resampling.NEAREST
            )
            checker.paste(frame_scaled, mask=frame_scaled.getchannel("A"))
            board.paste(checker, (x, top + label_height))
            draw.text((x + 8, top + label_height + 7), str(column), fill=(35, 30, 42), font=index_font)
    output.parent.mkdir(parents=True, exist_ok=True)
    board.save(output, quality=96, subsampling=0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the Zi Ling daily-motion RIFE pilot.")
    parser.add_argument("anchors", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--rife-root", type=Path, required=True,
                        help="Existing RIFE installation containing rife-ncnn-vulkan.exe and rife-anime.")
    args = parser.parse_args()
    if not (args.rife_root / "rife-ncnn-vulkan.exe").is_file() or not (args.rife_root / "rife-anime").is_dir():
        parser.error("--rife-root must contain rife-ncnn-vulkan.exe and rife-anime")

    source = args.anchors / "cells-192x208"
    anchors = {
        path.stem.split("-", 1)[1]: _load(path) for path in sorted(source.glob("*.png"))
    }
    work_root = ROOT / "tmp" / "ziling-daily-motion-rife-work"
    actions = {
        "合手见礼 RIFE 试片": build_hand_salute(anchors, work_root, args.rife_root),
        "轻拢面纱 RIFE 试片": build_veil_touch(anchors, work_root, args.rife_root),
    }
    args.output.mkdir(parents=True, exist_ok=True)
    for action_name, frames in actions.items():
        safe_name = "hand-salute" if action_name.startswith("合手") else "veil-touch"
        action_dir = args.output / safe_name
        action_dir.mkdir(parents=True, exist_ok=True)
        for index, frame in enumerate(frames):
            frame.save(action_dir / f"{index:02d}.png", optimize=True)
        frames[0].save(
            args.output / f"{safe_name}-pilot.webp",
            save_all=True,
            append_images=frames[1:],
            duration=150,
            loop=0,
            lossless=True,
            method=6,
        )
    _save_review(actions, args.output / "ziling-daily-motion-pilot-review-v1.jpg")


if __name__ == "__main__":
    main()
