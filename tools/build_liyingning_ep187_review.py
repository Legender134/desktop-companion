from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from liyingning_ep187_contract import load_contract


ROOT = Path(__file__).resolve().parents[1]
ASSET_DIR = ROOT / "tools" / "assets" / "liyingning" / "rebuild-ep187-v1"
MASTER = ASSET_DIR / "transparent" / "liyingning-ep187-master-v1.png"
OUTPUT_DIR = ROOT / "work" / "liyingning-ep187-preview"
MASTER_REVIEW = OUTPUT_DIR / "master-review-v1.jpg"
CORE_REVIEW = OUTPUT_DIR / "core-keyposes-v1.jpg"
DRAW_SABER_REVIEW = OUTPUT_DIR / "draw-saber-keyposes-v1.jpg"
BOARD_SIZE = (1600, 600)
CELL_SIZE = (320, 300)
RUNTIME_SIZE = (192, 208)
CORE_CELL_SIZE = (280, 240)
CORE_GROUPS = {
    "IDLE": ("idle-open", "idle-blink"),
    "MOVE RIGHT": (
        "move-right-contact",
        "move-right-pass",
        "move-right-high",
        "move-right-push",
    ),
    "MOVE LEFT": (
        "move-left-contact",
        "move-left-pass",
        "move-left-high",
        "move-left-push",
    ),
    "EMPTY-HAND SALUTE": (
        "salute-ready",
        "salute-join",
        "salute-bow",
        "salute-hold",
        "salute-recover",
    ),
}
DRAW_SABER_PHASES = ("ready", "grip", "draw", "clear", "display", "return")


def _checkerboard(size: tuple[int, int], tile: int = 20) -> Image.Image:
    background = Image.new("RGBA", size, (238, 239, 243, 255))
    draw = ImageDraw.Draw(background)
    for y in range(0, size[1], tile):
        for x in range(0, size[0], tile):
            if (x // tile + y // tile) % 2:
                draw.rectangle(
                    (x, y, min(x + tile, size[0]), min(y + tile, size[1])),
                    fill=(205, 208, 215, 255),
                )
    return background


def _alpha_bbox(image: Image.Image) -> tuple[int, int, int, int]:
    bbox = image.getchannel("A").point(lambda value: 255 if value >= 16 else 0).getbbox()
    if bbox is None:
        raise ValueError(f"master has no visible pixels: {MASTER}")
    return bbox


def _fit(image: Image.Image, box: tuple[int, int], scale: float = 1.0) -> Image.Image:
    ratio = min(box[0] / image.width, box[1] / image.height) * scale
    size = (max(1, round(image.width * ratio)), max(1, round(image.height * ratio)))
    return image.resize(size, Image.Resampling.LANCZOS)


def _label(cell: Image.Image, title: str) -> None:
    draw = ImageDraw.Draw(cell)
    draw.rectangle((0, 0, cell.width, 26), fill=(18, 21, 28, 220))
    draw.text((8, 7), title, fill=(245, 247, 250, 255), font=ImageFont.load_default())


def _full_body_cell(
    master: Image.Image,
    title: str,
    background: Image.Image,
    scale: float = 1.0,
) -> Image.Image:
    cell = background.copy()
    fitted = _fit(master, (286, 258), scale=scale)
    x = (cell.width - fitted.width) // 2
    y = 30 + max(0, 264 - fitted.height)
    cell.alpha_composite(fitted, (x, y))
    _label(cell, title)
    return cell


def _crop_cell(
    source: Image.Image,
    crop: tuple[int, int, int, int],
    title: str,
) -> Image.Image:
    cell = _checkerboard(CELL_SIZE, tile=16)
    detail = source.crop(crop)
    fitted = _fit(detail, (296, 256))
    cell.alpha_composite(fitted, ((cell.width - fitted.width) // 2, 30))
    _label(cell, title)
    return cell


def _runtime_cell(master: Image.Image, title: str, background: tuple[int, int, int, int]) -> Image.Image:
    cell = Image.new("RGBA", CELL_SIZE, background)
    runtime = Image.new("RGBA", RUNTIME_SIZE, (0, 0, 0, 0))
    fitted = _fit(master, (184, 200))
    runtime.alpha_composite(
        fitted,
        ((runtime.width - fitted.width) // 2, runtime.height - fitted.height - 4),
    )
    x = (cell.width - runtime.width) // 2
    y = 52
    cell.alpha_composite(runtime, (x, y))
    draw = ImageDraw.Draw(cell)
    draw.rectangle((x, y, x + runtime.width - 1, y + runtime.height - 1), outline=(59, 130, 246, 255), width=1)
    _label(cell, title)
    return cell


def build_master_review() -> Path:
    contract = load_contract()
    if contract["weaponStates"]["default"] != "sheathed_horizontal_rear_right":
        raise ValueError("review requires the Episode 187 default weapon state")
    if not MASTER.is_file():
        raise FileNotFoundError(f"missing master: {MASTER}")

    with Image.open(MASTER) as source:
        canvas = source.convert("RGBA")
    bbox = _alpha_bbox(canvas)
    master = canvas.crop(bbox)
    width, height = master.size

    face_crop = (round(width * 0.25), 0, round(width * 0.76), round(height * 0.38))
    waist_crop = (0, round(height * 0.24), width, round(height * 0.67))

    cells = [
        _full_body_cell(master, "FULL BODY / LIGHT", Image.new("RGBA", CELL_SIZE, (241, 243, 247, 255))),
        _full_body_cell(master, "FULL BODY / DARK", Image.new("RGBA", CELL_SIZE, (24, 28, 38, 255))),
        _full_body_cell(master, "FULL BODY / CHECKER", _checkerboard(CELL_SIZE)),
        _crop_cell(master, face_crop, "FACE + HAIR"),
        _runtime_cell(master, "RUNTIME 192x208 / LIGHT", (241, 243, 247, 255)),
        _full_body_cell(master, "RUNTIME READ 75%", Image.new("RGBA", CELL_SIZE, (241, 243, 247, 255)), scale=0.75),
        _runtime_cell(master, "RUNTIME 192x208 / DARK", (24, 28, 38, 255)),
        _runtime_cell(master, "RUNTIME 192x208 / CHECKER", (205, 208, 215, 255)),
        _crop_cell(master, waist_crop, "WAIST + HORIZONTAL SHEATH"),
        _crop_cell(master, (0, round(height * 0.60), width, height), "BOOTS + LOWER HEM"),
    ]

    board = Image.new("RGBA", BOARD_SIZE, (18, 21, 28, 255))
    for index, cell in enumerate(cells):
        x = (index % 5) * CELL_SIZE[0]
        y = (index // 5) * CELL_SIZE[1]
        board.alpha_composite(cell, (x, y))

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    board.convert("RGB").save(MASTER_REVIEW, quality=95, subsampling=0)
    return MASTER_REVIEW


def _load_pose(slug: str) -> Image.Image:
    path = ASSET_DIR / "transparent" / f"liyingning-ep187-{slug}-v1.png"
    if not path.is_file():
        raise FileNotFoundError(f"missing core pose: {path}")
    with Image.open(path) as source:
        image = source.convert("RGBA")
    return image.crop(_alpha_bbox(image))


def _core_source_cell(pose: Image.Image, title: str) -> Image.Image:
    cell = _checkerboard(CORE_CELL_SIZE, tile=14)
    fitted = _fit(pose, (250, 204))
    cell.alpha_composite(fitted, ((cell.width - fitted.width) // 2, 30))
    _label(cell, title)
    return cell


def _core_runtime_cell(pose: Image.Image, title: str) -> Image.Image:
    cell = Image.new("RGBA", CORE_CELL_SIZE, (24, 28, 38, 255))
    runtime = Image.new("RGBA", RUNTIME_SIZE, (0, 0, 0, 0))
    fitted = _fit(pose, (184, 200))
    runtime.alpha_composite(
        fitted,
        ((runtime.width - fitted.width) // 2, runtime.height - fitted.height - 4),
    )
    x = (cell.width - runtime.width) // 2
    y = 30
    cell.alpha_composite(runtime, (x, y))
    ImageDraw.Draw(cell).rectangle(
        (x, y, x + runtime.width - 1, y + runtime.height - 1),
        outline=(59, 130, 246, 255),
        width=1,
    )
    _label(cell, title)
    return cell


def build_core_review() -> Path:
    contract = load_contract()
    if contract["weaponStates"]["salute"] != "sheathed_hands_empty":
        raise ValueError("core review requires the Episode 187 empty-hand salute")

    board = Image.new("RGBA", (1400, 1920), (18, 21, 28, 255))
    for group_index, (group, slugs) in enumerate(CORE_GROUPS.items()):
        source_y = group_index * CORE_CELL_SIZE[1] * 2
        runtime_y = source_y + CORE_CELL_SIZE[1]
        for column, slug in enumerate(slugs):
            pose = _load_pose(slug)
            x = column * CORE_CELL_SIZE[0]
            board.alpha_composite(
                _core_source_cell(pose, f"{group} / {slug} / SOURCE"),
                (x, source_y),
            )
            board.alpha_composite(
                _core_runtime_cell(pose, f"{group} / {slug} / 192x208"),
                (x, runtime_y),
            )

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    board.convert("RGB").save(CORE_REVIEW, quality=95, subsampling=0)
    return CORE_REVIEW


def build_draw_saber_review() -> Path:
    contract = load_contract()
    if contract["selectedLegacyAssets"] != ["liyingning-weapon-reference-v7.png"]:
        raise ValueError("draw-saber review requires the selected v7 saber template")

    board = Image.new("RGBA", (1680, 480), (18, 21, 28, 255))
    for column, phase in enumerate(DRAW_SABER_PHASES):
        pose = _load_pose(f"draw-saber-{phase}")
        x = column * CORE_CELL_SIZE[0]
        board.alpha_composite(
            _core_source_cell(pose, f"DRAW SABER / {phase} / SOURCE"),
            (x, 0),
        )
        board.alpha_composite(
            _core_runtime_cell(pose, f"DRAW SABER / {phase} / 192x208"),
            (x, CORE_CELL_SIZE[1]),
        )

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    board.convert("RGB").save(DRAW_SABER_REVIEW, quality=95, subsampling=0)
    return DRAW_SABER_REVIEW


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "master"
    if mode == "master":
        output = build_master_review()
    elif mode == "core":
        output = build_core_review()
    elif mode == "draw-saber":
        output = build_draw_saber_review()
    else:
        raise SystemExit(f"unsupported review mode: {mode}")
    print(output)


if __name__ == "__main__":
    main()
