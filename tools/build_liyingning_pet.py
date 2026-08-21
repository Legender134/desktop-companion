from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[1]
ASSET_ROOT = (
    ROOT
    / "tools"
    / "assets"
    / "liyingning"
    / "rebuild-ep187-v1"
    / "transparent"
)
DEFAULT_PACK_DIR = (
    ROOT / "src" / "shiyi_desktop_pet" / "resources" / "pets" / "liyingning"
)
DEFAULT_PREVIEW_DIR = ROOT / "work" / "liyingning-ep187-preview"

CELL_WIDTH = 192
CELL_HEIGHT = 208
ATLAS_COLUMNS = 12
ATLAS_ROWS = 5
FOOTLINE_Y = 204
ACTION_ORDER = ("idle", "moveRight", "moveLeft", "salute", "drawSaber")


@dataclass(frozen=True)
class ActionPreview:
    label: str
    frames: tuple[Image.Image, ...]
    durations: tuple[int, ...]
    loop: bool


IDLE_DURATIONS = (420, 360, 260, 90, 110, 280, 420, 560)
MOVE_DURATIONS = (150, 130, 150, 170, 150, 130, 150, 170)
SALUTE_DURATIONS = (180, 160, 200, 260, 500, 220, 180, 180, 220, 300)
DRAW_SABER_DURATIONS = (220, 180, 200, 220, 320, 550, 220, 200, 180, 220, 240, 300)

IDLE_SOURCE_NAMES = (
    "liyingning-ep187-idle-open-v1.png",
    "liyingning-ep187-idle-blink-v1.png",
)
RIGHT_MOVE_SOURCE_NAMES = (
    "liyingning-ep187-move-right-contact-v1.png",
    "liyingning-ep187-move-right-pass-v1.png",
    "liyingning-ep187-move-right-high-v1.png",
    "liyingning-ep187-move-right-push-v1.png",
)
LEFT_MOVE_SOURCE_NAMES = (
    "liyingning-ep187-move-left-contact-v1.png",
    "liyingning-ep187-move-left-pass-v1.png",
    "liyingning-ep187-move-left-high-v1.png",
    "liyingning-ep187-move-left-push-v1.png",
)
SALUTE_SOURCE_NAMES = (
    "liyingning-ep187-salute-ready-v1.png",
    "liyingning-ep187-salute-join-v1.png",
    "liyingning-ep187-salute-bow-v1.png",
    "liyingning-ep187-salute-hold-v1.png",
    "liyingning-ep187-salute-recover-v1.png",
)
DRAW_SABER_SOURCE_NAMES = (
    "liyingning-ep187-draw-saber-ready-v1.png",
    "liyingning-ep187-draw-saber-grip-v1.png",
    "liyingning-ep187-draw-saber-draw-v1.png",
    "liyingning-ep187-draw-saber-clear-v1.png",
    "liyingning-ep187-draw-saber-display-v1.png",
    "liyingning-ep187-draw-saber-return-v1.png",
)


def _load_rgba(path: Path) -> Image.Image:
    if not path.is_file():
        raise FileNotFoundError(f"Missing Li Yingning source asset: {path}")
    with Image.open(path) as source:
        return source.convert("RGBA")


def _alpha_bbox(image: Image.Image, threshold: int = 8) -> tuple[int, int, int, int]:
    bbox = image.getchannel("A").point(
        lambda alpha: 255 if alpha >= threshold else 0
    ).getbbox()
    if bbox is None:
        raise ValueError("Source asset has no visible pixels")
    return bbox


def _normalize_source(source_name: str) -> Image.Image:
    image = _load_rgba(ASSET_ROOT / source_name)
    left, top, right, bottom = _alpha_bbox(image)
    left = max(0, left - 2)
    top = max(0, top - 2)
    right = min(image.width, right + 2)
    bottom = min(image.height, bottom + 2)
    subject = image.crop((left, top, right, bottom))

    max_width = CELL_WIDTH - 8
    max_height = FOOTLINE_Y - 6
    scale = min(max_width / subject.width, max_height / subject.height)
    size = (
        max(1, round(subject.width * scale)),
        max(1, round(subject.height * scale)),
    )
    subject = subject.resize(size, Image.Resampling.LANCZOS)
    cell = Image.new("RGBA", (CELL_WIDTH, CELL_HEIGHT), (0, 0, 0, 0))
    x = (CELL_WIDTH - subject.width) // 2
    y = FOOTLINE_Y - subject.height
    cell.alpha_composite(subject, (x, y))
    return cell


def _load_normalized(names: tuple[str, ...]) -> tuple[Image.Image, ...]:
    return tuple(_normalize_source(name) for name in names)


def build_actions() -> dict[str, ActionPreview]:
    idle_open, idle_blink = _load_normalized(IDLE_SOURCE_NAMES)
    right_contact, right_pass, right_high, right_push = _load_normalized(
        RIGHT_MOVE_SOURCE_NAMES
    )
    left_contact, left_pass, left_high, left_push = _load_normalized(
        LEFT_MOVE_SOURCE_NAMES
    )
    salute_ready, salute_join, salute_bow, salute_hold, salute_recover = (
        _load_normalized(SALUTE_SOURCE_NAMES)
    )
    draw_ready, draw_grip, draw, draw_clear, draw_display, draw_return = (
        _load_normalized(DRAW_SABER_SOURCE_NAMES)
    )

    return {
        "idle": ActionPreview(
            "Idle",
            (
                idle_open,
                idle_open,
                idle_open,
                idle_blink,
                idle_blink,
                idle_open,
                idle_open,
                idle_open,
            ),
            IDLE_DURATIONS,
            True,
        ),
        "moveRight": ActionPreview(
            "Walk right",
            (
                right_contact,
                right_pass,
                right_high,
                right_push,
                right_contact,
                right_pass,
                right_high,
                right_push,
            ),
            MOVE_DURATIONS,
            True,
        ),
        "moveLeft": ActionPreview(
            "Walk left",
            (
                left_contact,
                left_pass,
                left_high,
                left_push,
                left_contact,
                left_pass,
                left_high,
                left_push,
            ),
            MOVE_DURATIONS,
            True,
        ),
        "salute": ActionPreview(
            "Empty-hand salute",
            (
                salute_ready,
                salute_join,
                salute_bow,
                salute_hold,
                salute_hold,
                salute_bow,
                salute_join,
                salute_recover,
                salute_ready,
                salute_ready,
            ),
            SALUTE_DURATIONS,
            False,
        ),
        "drawSaber": ActionPreview(
            "Draw ice saber",
            (
                draw_ready,
                draw_grip,
                draw,
                draw_clear,
                draw_display,
                draw_display,
                draw_clear,
                draw_return,
                draw_grip,
                draw_ready,
                draw_ready,
                draw_ready,
            ),
            DRAW_SABER_DURATIONS,
            False,
        ),
    }


def build_atlas(actions: dict[str, ActionPreview]) -> Image.Image:
    atlas = Image.new(
        "RGBA",
        (ATLAS_COLUMNS * CELL_WIDTH, ATLAS_ROWS * CELL_HEIGHT),
        (0, 0, 0, 0),
    )
    for row, action_name in enumerate(ACTION_ORDER):
        for column, frame in enumerate(actions[action_name].frames):
            atlas.alpha_composite(frame, (column * CELL_WIDTH, row * CELL_HEIGHT))
    return atlas


def build_manifest() -> dict[str, object]:
    return {
        "id": "liyingning",
        "displayName": "李缨宁",
        "description": (
            "《凡人修仙传》第187话造型的李缨宁桌面灵伴，保留黑色半束长发、双侧细辫、"
            "灰白左袖、青绿右袖、棕褐胸甲与黄色垂带；默认兵器横佩于右后腰，正片抱拳拜见"
            "为空手动作，冰蓝化刀仅在独立出鞘互动中出现。"
        ),
        "spriteVersionNumber": 3,
        "spritesheetPath": "spritesheet.webp",
        "iconFrame": {"row": 0, "column": 0},
        "actions": {
            "idle": {
                "label": "静候前辈",
                "role": "idle",
                "row": 0,
                "frameCount": 8,
                "frameDurations": list(IDLE_DURATIONS),
                "loop": True,
                "showInMenu": True,
            },
            "moveRight": {
                "label": "轻步向右",
                "role": "move",
                "direction": "right",
                "row": 1,
                "frameCount": 8,
                "frameDurations": list(MOVE_DURATIONS),
                "loop": True,
                "autoplayWeight": 19,
                "showInMenu": True,
            },
            "moveLeft": {
                "label": "轻步向左",
                "role": "move",
                "direction": "left",
                "row": 2,
                "frameCount": 8,
                "frameDurations": list(MOVE_DURATIONS),
                "loop": True,
                "autoplayWeight": 19,
                "showInMenu": True,
            },
            "salute": {
                "label": "抱拳拜见",
                "role": "interaction",
                "row": 3,
                "frameCount": 10,
                "frameDurations": list(SALUTE_DURATIONS),
                "loop": False,
                "repeatCount": 1,
                "autoplayWeight": 4,
                "cooldownMs": 16000,
                "showInMenu": True,
            },
            "drawSaber": {
                "label": "化刀出鞘",
                "role": "interaction",
                "row": 4,
                "frameCount": 12,
                "frameDurations": list(DRAW_SABER_DURATIONS),
                "loop": False,
                "repeatCount": 1,
                "autoplayWeight": 3,
                "cooldownMs": 22000,
                "showInMenu": True,
            },
        },
    }


def _background(size: tuple[int, int], color: tuple[int, int, int]) -> Image.Image:
    return Image.new("RGBA", size, (*color, 255))


def _checkerboard(size: tuple[int, int]) -> Image.Image:
    board = Image.new("RGBA", size, (235, 239, 242, 255))
    draw = ImageDraw.Draw(board)
    tile = 16
    for y in range(0, size[1], tile):
        for x in range(0, size[0], tile):
            if (x // tile + y // tile) % 2:
                draw.rectangle(
                    (x, y, x + tile - 1, y + tile - 1),
                    fill=(205, 212, 217, 255),
                )
    return board


def _write_contact_sheet(
    atlas: Image.Image,
    output: Path,
    background: Image.Image,
) -> None:
    sheet = background
    sheet.alpha_composite(atlas)
    draw = ImageDraw.Draw(sheet)
    for column in range(ATLAS_COLUMNS + 1):
        x = column * CELL_WIDTH
        draw.line((x, 0, x, sheet.height), fill=(72, 82, 90, 160), width=1)
    for row in range(ATLAS_ROWS + 1):
        y = row * CELL_HEIGHT
        draw.line((0, y, sheet.width, y), fill=(72, 82, 90, 160), width=1)
    sheet.convert("RGB").save(output, quality=95)


def _write_action_preview(action: ActionPreview, output: Path) -> None:
    frames: list[Image.Image] = []
    font = ImageFont.load_default()
    for frame in action.frames:
        canvas = _background((CELL_WIDTH, CELL_HEIGHT + 24), (24, 32, 39))
        canvas.alpha_composite(frame, (0, 24))
        ImageDraw.Draw(canvas).text((6, 6), action.label, fill=(235, 240, 244), font=font)
        frames.append(canvas)
    frames[0].save(
        output,
        "WEBP",
        save_all=True,
        append_images=frames[1:],
        duration=list(action.durations),
        loop=0 if action.loop else 1,
        lossless=True,
        method=6,
    )


def _write_scale_check(frame: Image.Image, output: Path) -> None:
    scales = (75, 100, 125)
    backgrounds = ((24, 32, 39), (205, 215, 220))
    panel_width = 300
    panel_height = 310
    canvas = Image.new(
        "RGBA",
        (panel_width * len(scales), panel_height * len(backgrounds)),
        (0, 0, 0, 0),
    )
    font = ImageFont.load_default()
    for row, background in enumerate(backgrounds):
        for column, scale_percent in enumerate(scales):
            panel_x = column * panel_width
            panel_y = row * panel_height
            ImageDraw.Draw(canvas).rectangle(
                (panel_x, panel_y, panel_x + panel_width, panel_y + panel_height),
                fill=(*background, 255),
            )
            size = (
                round(CELL_WIDTH * scale_percent / 100),
                round(CELL_HEIGHT * scale_percent / 100),
            )
            scaled = frame.resize(size, Image.Resampling.LANCZOS)
            x = panel_x + (panel_width - scaled.width) // 2
            y = panel_y + 38 + (panel_height - 48 - scaled.height) // 2
            canvas.alpha_composite(scaled, (x, y))
            color = (32, 39, 44) if sum(background) > 430 else (235, 240, 244)
            ImageDraw.Draw(canvas).text(
                (panel_x + 14, panel_y + 12),
                f"{scale_percent}%",
                fill=color,
                font=font,
            )
    canvas.convert("RGB").save(output, quality=95)


def _audit(atlas: Image.Image, actions: dict[str, ActionPreview]) -> dict[str, object]:
    expected_size = (ATLAS_COLUMNS * CELL_WIDTH, ATLAS_ROWS * CELL_HEIGHT)
    if atlas.size != expected_size:
        raise AssertionError(f"Unexpected atlas size: {atlas.size}")
    metrics: dict[str, list[dict[str, object]]] = {}
    for action_name in ACTION_ORDER:
        action_metrics: list[dict[str, object]] = []
        for index, frame in enumerate(actions[action_name].frames):
            bbox = _alpha_bbox(frame, threshold=32)
            if bbox[3] > FOOTLINE_Y + 1:
                raise AssertionError(f"{action_name}[{index}] crosses foot line: {bbox}")
            if bbox[3] - bbox[1] < 140:
                raise AssertionError(f"{action_name}[{index}] is too small: {bbox}")
            action_metrics.append(
                {
                    "frame": index,
                    "bbox": list(bbox),
                    "width": bbox[2] - bbox[0],
                    "height": bbox[3] - bbox[1],
                }
            )
        metrics[action_name] = action_metrics
    return {
        "cellSize": [CELL_WIDTH, CELL_HEIGHT],
        "atlasSize": list(atlas.size),
        "footlineY": FOOTLINE_Y,
        "actions": metrics,
    }


def build(pack_dir: Path, preview_dir: Path) -> None:
    actions = build_actions()
    atlas = build_atlas(actions)
    audit = _audit(atlas, actions)

    pack_dir.mkdir(parents=True, exist_ok=True)
    preview_dir.mkdir(parents=True, exist_ok=True)
    atlas.save(pack_dir / "spritesheet.webp", "WEBP", lossless=True, method=6)
    (pack_dir / "pet.json").write_text(
        json.dumps(build_manifest(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    _write_contact_sheet(
        atlas,
        preview_dir / "atlas-contact-v1.jpg",
        _checkerboard(atlas.size),
    )
    _write_contact_sheet(
        atlas,
        preview_dir / "atlas-contact-dark-v1.jpg",
        _background(atlas.size, (24, 32, 39)),
    )
    for action_name in ACTION_ORDER:
        _write_action_preview(
            actions[action_name], preview_dir / f"{action_name}-preview-v1.webp"
        )
    _write_scale_check(actions["idle"].frames[0], preview_dir / "scale-check-v1.jpg")
    (preview_dir / "metrics.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    print(f"Wrote {pack_dir / 'pet.json'}")
    print(f"Wrote {pack_dir / 'spritesheet.webp'}")
    print(f"Wrote previews to {preview_dir}")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build the Episode 187 Li Yingning v3 pet pack."
    )
    parser.add_argument("--pack-dir", type=Path, default=DEFAULT_PACK_DIR)
    parser.add_argument("--preview-dir", type=Path, default=DEFAULT_PREVIEW_DIR)
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    build(args.pack_dir, args.preview_dir)
