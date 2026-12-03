from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
OUTPUT = ASSET / "quality-gate-v2"
CELL = (192, 208)
FOOTLINE = 202


def font(size: int) -> ImageFont.ImageFont:
    for candidate in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if candidate.exists():
            return ImageFont.truetype(str(candidate), size)
    return ImageFont.load_default()


def trim(image: Image.Image, padding: int = 8) -> Image.Image:
    bbox = image.getchannel("A").getbbox()
    if bbox is None:
        raise ValueError("empty pose")
    left, top, right, bottom = bbox
    return image.crop(
        (
            max(0, left - padding),
            max(0, top - padding),
            min(image.width, right + padding),
            min(image.height, bottom + padding),
        )
    )


def split_three(path: Path) -> list[Image.Image]:
    image = Image.open(path).convert("RGBA")
    alpha = image.getchannel("A")
    visible = [alpha.crop((x, 0, x + 1, image.height)).getbbox() is not None for x in range(image.width)]
    spans: list[tuple[int, int]] = []
    start: int | None = None
    for x, occupied in enumerate((*visible, False)):
        if occupied and start is None:
            start = x
        elif not occupied and start is not None:
            if x - start >= 3:
                spans.append((start, x))
            start = None
    if len(spans) != 3:
        raise ValueError(f"expected three separated poses, found {len(spans)}")
    bounds = [0, (spans[0][1] + spans[1][0]) // 2, (spans[1][1] + spans[2][0]) // 2, image.width]
    return [trim(image.crop((bounds[i], 0, bounds[i + 1], image.height))) for i in range(3)]


def split_grid(path: Path, rows: int, columns: int) -> list[Image.Image]:
    image = Image.open(path).convert("RGBA")
    alpha = image.getchannel("A")
    result: list[Image.Image] = []
    for row in range(rows):
        top = row * image.height // rows
        bottom = (row + 1) * image.height // rows
        row_alpha = alpha.crop((0, top, image.width, bottom))
        visible = [row_alpha.crop((x, 0, x + 1, row_alpha.height)).getbbox() is not None for x in range(image.width)]
        spans: list[tuple[int, int]] = []
        start: int | None = None
        for x, occupied in enumerate((*visible, False)):
            if occupied and start is None:
                start = x
            elif not occupied and start is not None:
                if x - start >= 3:
                    spans.append((start, x))
                start = None
        if len(spans) != columns:
            raise ValueError(f"{path}: expected {columns} poses in row {row}, found {len(spans)}")
        bounds = [0]
        bounds.extend((spans[index][1] + spans[index + 1][0]) // 2 for index in range(columns - 1))
        bounds.append(image.width)
        result.extend(trim(image.crop((bounds[column], top, bounds[column + 1], bottom))) for column in range(columns))
    return result


def normalize(poses: list[Image.Image]) -> list[Image.Image]:
    scale = min(184 / max(pose.width for pose in poses), 198 / max(pose.height for pose in poses))
    frames: list[Image.Image] = []
    for pose in poses:
        resized = pose.resize((round(pose.width * scale), round(pose.height * scale)), Image.Resampling.LANCZOS)
        cell = Image.new("RGBA", CELL, (0, 0, 0, 0))
        cell.alpha_composite(resized, ((CELL[0] - resized.width) // 2, FOOTLINE - resized.height))
        frames.append(cell)
    return frames


def normalize_flying(poses: list[Image.Image]) -> list[Image.Image]:
    """Fit horizontal flight inside Nangong Wan's centered movement envelope."""

    scale = min(188 / max(pose.width for pose in poses), 172 / max(pose.height for pose in poses))
    frames: list[Image.Image] = []
    for pose in poses:
        resized = pose.resize((round(pose.width * scale), round(pose.height * scale)), Image.Resampling.LANCZOS)
        cell = Image.new("RGBA", CELL, (0, 0, 0, 0))
        cell.alpha_composite(resized, ((CELL[0] - resized.width) // 2, (CELL[1] - resized.height) // 2))
        frames.append(cell)
    return frames


def load_nangongwan(name: str, indices: tuple[int, ...]) -> list[Image.Image]:
    root = ROOT / "tools" / "archives" / "nangongwan-complete-showcase-v2.4.6"
    manifest = json.loads((root / "pet.json").read_text(encoding="utf-8"))
    atlas = Image.open(root / "spritesheet.webp").convert("RGBA")
    columns = atlas.width // CELL[0]
    action = manifest["actions"][name]
    start = action["row"] * columns + action.get("startColumn", 0)
    result: list[Image.Image] = []
    for index in indices:
        row, column = divmod(start + index, columns)
        result.append(atlas.crop((column * CELL[0], row * CELL[1], (column + 1) * CELL[0], (row + 1) * CELL[1])))
    return result


def composite(frame: Image.Image, background: tuple[int, int, int, int]) -> Image.Image:
    tile = Image.new("RGBA", CELL, background)
    tile.alpha_composite(frame)
    return tile


def build_runtime_animation_review(
    nangongwan: list[Image.Image],
    ziling: list[Image.Image],
    labels: tuple[str, str],
    output: Path,
    durations: list[int],
) -> None:
    scale = 2
    label_height = 30
    gap = 12
    width = CELL[0] * scale * 2 + gap
    height = label_height + CELL[1] * scale
    frames: list[Image.Image] = []
    label_font = font(17)
    for index in range(max(len(nangongwan), len(ziling))):
        board = Image.new("RGB", (width, height), (230, 229, 234))
        draw = ImageDraw.Draw(board)
        draw.text((6, 5), labels[0], fill=(32, 30, 38), font=label_font)
        draw.text((CELL[0] * scale + gap + 6, 5), labels[1], fill=(32, 30, 38), font=label_font)
        left = composite(nangongwan[index % len(nangongwan)], (230, 229, 234, 255)).resize(
            (CELL[0] * scale, CELL[1] * scale), Image.Resampling.NEAREST
        )
        right = composite(ziling[index % len(ziling)], (230, 229, 234, 255)).resize(
            (CELL[0] * scale, CELL[1] * scale), Image.Resampling.NEAREST
        )
        board.paste(left.convert("RGB"), (0, label_height))
        board.paste(right.convert("RGB"), (CELL[0] * scale + gap, label_height))
        frames.append(board)
    frames[0].save(
        output,
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=0,
        lossless=True,
        method=6,
    )


def save_runtime_frames(actions: dict[str, list[Image.Image]]) -> None:
    """Materialize every planned atlas cell, including intentional holds."""

    root = OUTPUT / "runtime-frames"
    for action, frames in actions.items():
        action_dir = root / action
        action_dir.mkdir(parents=True, exist_ok=True)
        for index, frame in enumerate(frames):
            frame.save(action_dir / f"{index:02d}.png", optimize=True)


def main() -> None:
    neutral = Image.open(ASSET / "identity-master-v4" / "ziling-main-neutral-192x208-v4a.png").convert("RGBA")
    keyposes = normalize(split_three(OUTPUT / "hand-salute" / "source-sheet-alpha.png"))
    keypose_dir = OUTPUT / "hand-salute" / "keyposes-192x208"
    keypose_dir.mkdir(parents=True, exist_ok=True)
    for index, pose in enumerate(keyposes):
        pose.save(keypose_dir / f"{index:02d}.png", optimize=True)

    # Eight authored frames, with deliberate holds rather than artificial
    # interpolation. The implicit last-to-first transition returns to neutral.
    sequence = [neutral, keyposes[0], keyposes[1], keyposes[1], keyposes[2], keyposes[1], keyposes[0], neutral]
    durations = [220, 130, 170, 340, 260, 150, 130, 220]
    frame_dir = OUTPUT / "hand-salute" / "frames"
    frame_dir.mkdir(parents=True, exist_ok=True)
    for index, frame in enumerate(sequence):
        frame.save(frame_dir / f"{index:02d}.png", optimize=True)
    sequence[0].save(
        OUTPUT / "hand-salute" / "hand-salute-quality-gate-v2.webp",
        save_all=True,
        append_images=sequence[1:],
        duration=durations,
        loop=0,
        lossless=True,
        method=6,
    )

    veil_keyposes = normalize(split_three(OUTPUT / "veil-touch" / "source-sheet-alpha.png"))
    veil_dir = OUTPUT / "veil-touch" / "keyposes-192x208"
    veil_dir.mkdir(parents=True, exist_ok=True)
    for index, pose in enumerate(veil_keyposes):
        pose.save(veil_dir / f"{index:02d}.png", optimize=True)
    veil_touch = [neutral, veil_keyposes[0], veil_keyposes[1], veil_keyposes[1], veil_keyposes[2], veil_keyposes[0], neutral, neutral]
    veil_durations = [240, 140, 210, 320, 170, 130, 230, 300]
    veil_touch[0].save(
        OUTPUT / "veil-touch" / "veil-touch-quality-gate-v2.webp",
        save_all=True,
        append_images=veil_touch[1:],
        duration=veil_durations,
        loop=0,
        lossless=True,
        method=6,
    )

    quiet_review = normalize(split_three(OUTPUT / "quiet-listen" / "source-sheet-alpha.png"))
    quiet_review_dir = OUTPUT / "quiet-listen" / "review-keyposes-192x208"
    quiet_review_dir.mkdir(parents=True, exist_ok=True)
    for index, pose in enumerate(quiet_review):
        pose.save(quiet_review_dir / f"{index:02d}.png", optimize=True)
    # The centre source pose is intentionally rejected: its enlarged eyes
    # break the adult identity lock even at runtime size.
    quiet_keyposes = [quiet_review[0], quiet_review[2]]
    quiet_dir = OUTPUT / "quiet-listen" / "accepted-keyposes-192x208"
    quiet_dir.mkdir(parents=True, exist_ok=True)
    for index, pose in enumerate(quiet_keyposes):
        pose.save(quiet_dir / f"{index:02d}.png", optimize=True)
    quiet_listen = [neutral, quiet_keyposes[0], quiet_keyposes[0], quiet_keyposes[1], quiet_keyposes[1], quiet_keyposes[0], neutral, neutral]
    quiet_durations = [260, 180, 260, 330, 240, 160, 240, 340]
    quiet_listen[0].save(
        OUTPUT / "quiet-listen" / "quiet-listen-quality-gate-v2.webp",
        save_all=True,
        append_images=quiet_listen[1:],
        duration=quiet_durations,
        loop=0,
        lossless=True,
        method=6,
    )

    turn_keyposes = normalize(split_three(OUTPUT / "turn-back" / "source-sheet-alpha.png"))
    turn_dir = OUTPUT / "turn-back" / "keyposes-192x208"
    turn_dir.mkdir(parents=True, exist_ok=True)
    for index, pose in enumerate(turn_keyposes):
        pose.save(turn_dir / f"{index:02d}.png", optimize=True)
    turn_back = [neutral, turn_keyposes[0], turn_keyposes[0], turn_keyposes[1], turn_keyposes[1], turn_keyposes[1], turn_keyposes[2], turn_keyposes[2], turn_keyposes[0], neutral]
    turn_durations = [240, 140, 170, 190, 360, 220, 170, 180, 140, 260]
    turn_back[0].save(
        OUTPUT / "turn-back" / "turn-back-quality-gate-v2.webp",
        save_all=True,
        append_images=turn_back[1:],
        duration=turn_durations,
        loop=0,
        lossless=True,
        method=6,
    )

    idle_keyposes = normalize(split_three(OUTPUT / "idle" / "source-sheet-alpha.png"))
    idle_dir = OUTPUT / "idle" / "keyposes-192x208"
    idle_dir.mkdir(parents=True, exist_ok=True)
    for index, pose in enumerate(idle_keyposes):
        pose.save(idle_dir / f"{index:02d}.png", optimize=True)
    idle = [neutral, idle_keyposes[0], neutral, idle_keyposes[1], idle_keyposes[1], neutral, idle_keyposes[2], neutral]
    idle_durations = [360, 260, 340, 110, 120, 360, 300, 480]
    idle[0].save(
        OUTPUT / "idle" / "idle-quality-gate-v2.webp",
        save_all=True,
        append_images=idle[1:],
        duration=idle_durations,
        loop=0,
        lossless=True,
        method=6,
    )

    movement_keyposes = normalize_flying(
        split_grid(OUTPUT / "movement" / "source-sheet-continuous-alpha-v2.png", 2, 4)
    )
    movement_dir = OUTPUT / "movement" / "continuous-keyposes-192x208"
    movement_dir.mkdir(parents=True, exist_ok=True)
    for index, pose in enumerate(movement_keyposes):
        pose.save(movement_dir / f"{index:02d}.png", optimize=True)
    # Four independently drawn airborne poses play forward and backward. The
    # first and final cells are byte-identical, so the loop never lands or
    # cross-fades through a ghosted double image.
    move_right = [movement_keyposes[index] for index in (0, 1, 2, 3, 3, 2, 1, 0)]
    move_left = [movement_keyposes[index] for index in (4, 5, 6, 7, 7, 6, 5, 4)]
    movement_durations = [100] * 8
    for name, frames in (("moveRight", move_right), ("moveLeft", move_left)):
        frames[0].save(
            OUTPUT / "movement" / f"{name}-quality-gate-v2.webp",
            save_all=True,
            append_images=frames[1:],
            duration=movement_durations,
            loop=0,
            lossless=True,
            method=6,
        )

    rows = {
        "南宫婉 idle": load_nangongwan("idle", (0, 1, 2, 3, 4, 5, 6, 7)),
        "紫灵 idle v2": idle,
        "南宫婉 moveRight": load_nangongwan("moveRight", (0, 1, 2, 3, 4, 5, 6, 7)),
        "紫灵 moveRight v2": move_right,
        "南宫婉 moveLeft": load_nangongwan("moveLeft", (0, 1, 2, 3, 4, 5, 6, 7)),
        "紫灵 moveLeft v2": move_left,
        "南宫婉 foldArms": load_nangongwan("foldArms", (0, 1, 2, 3, 4, 5, 6, 7)),
        "南宫婉 listen": load_nangongwan("listen", (0, 1, 2, 3, 4, 5, 6, 7)),
        "紫灵 handSalute v2": sequence,
        "紫灵 veilTouch v2": veil_touch,
        "紫灵 quietListen v2": quiet_listen,
        "紫灵 turnBack v2": turn_back,
    }
    runtime_actions = {
        "idle": idle,
        "moveRight": move_right,
        "moveLeft": move_left,
        "handSalute": sequence,
        "veilTouch": veil_touch,
        "quietListen": quiet_listen,
        "turnBack": turn_back,
    }
    save_runtime_frames(runtime_actions)
    scale = 2
    label_height = 36
    row_height = label_height + CELL[1] * scale
    review_columns = max(len(frames) for frames in rows.values())
    board = Image.new("RGB", (review_columns * CELL[0] * scale, len(rows) * row_height), (25, 23, 30))
    draw = ImageDraw.Draw(board)
    title_font = font(20)
    for row_index, (name, frames) in enumerate(rows.items()):
        top = row_index * row_height
        draw.text((8, top + 7), name, fill=(244, 241, 247), font=title_font)
        for column, frame in enumerate(frames):
            tile = composite(frame, (230, 229, 234, 255)).resize(
                (CELL[0] * scale, CELL[1] * scale), Image.Resampling.NEAREST
            )
            board.paste(tile.convert("RGB"), (column * CELL[0] * scale, top + label_height))
    board.save(OUTPUT / "ziling-vs-nangongwan-core-quality-gate-v2.jpg", quality=96, subsampling=0)

    build_runtime_animation_review(
        load_nangongwan("idle", (0, 1, 2, 3, 4, 5, 6, 7)),
        idle,
        ("南宫婉 idle", "紫灵 idle v2"),
        OUTPUT / "runtime-motion-idle-comparison-v2.webp",
        idle_durations,
    )
    build_runtime_animation_review(
        load_nangongwan("moveRight", (0, 1, 2, 3, 4, 5, 6, 7)),
        move_right,
        ("南宫婉 moveRight", "紫灵 moveRight v2"),
        OUTPUT / "runtime-motion-move-right-comparison-v2.webp",
        movement_durations,
    )
    build_runtime_animation_review(
        load_nangongwan("listen", (0, 1, 2, 3, 4, 5, 6, 7)),
        quiet_listen,
        ("南宫婉 listen", "紫灵 quietListen v2"),
        OUTPUT / "runtime-motion-listen-comparison-v2.webp",
        quiet_durations,
    )

    audit = {
        "cellSize": CELL,
        "method": "independently drawn key-pose candidates plus deliberate holds; no interpolation; identity lock requires separate manual review",
        "actions": {
            "idle": {"frameCount": 8, "durationsMs": idle_durations, "alphaBoxes": [frame.getchannel("A").getbbox() for frame in idle]},
            "moveRight": {"frameCount": 8, "durationsMs": movement_durations, "alphaBoxes": [frame.getchannel("A").getbbox() for frame in move_right]},
            "moveLeft": {"frameCount": 8, "durationsMs": movement_durations, "alphaBoxes": [frame.getchannel("A").getbbox() for frame in move_left]},
            "handSalute": {"frameCount": len(sequence), "durationsMs": durations, "alphaBoxes": [frame.getchannel("A").getbbox() for frame in sequence]},
            "veilTouch": {"frameCount": len(veil_touch), "durationsMs": veil_durations, "alphaBoxes": [frame.getchannel("A").getbbox() for frame in veil_touch]},
            "quietListen": {"frameCount": len(quiet_listen), "durationsMs": quiet_durations, "alphaBoxes": [frame.getchannel("A").getbbox() for frame in quiet_listen], "rejectedSourcePose": 1, "rejectionReason": "oversized eyes broke adult identity lock"},
            "turnBack": {"frameCount": len(turn_back), "durationsMs": turn_durations, "alphaBoxes": [frame.getchannel("A").getbbox() for frame in turn_back]},
        },
        "allCornersTransparent": all(
            all(frame.getpixel(point)[3] == 0 for point in ((0, 0), (191, 0), (0, 207), (191, 207)))
            for frames in (idle, move_right, move_left, sequence, veil_touch, quiet_listen, turn_back)
            for frame in frames
        ),
        "exactNeutralBoundary": sequence[0].tobytes() == sequence[-1].tobytes(),
        "exactVeilBoundary": veil_touch[0].tobytes() == veil_touch[-1].tobytes(),
        "exactQuietListenBoundary": quiet_listen[0].tobytes() == quiet_listen[-1].tobytes(),
        "exactTurnBackBoundary": turn_back[0].tobytes() == turn_back[-1].tobytes(),
        "exactMovementBoundaries": {
            "moveRight": move_right[0].tobytes() == move_right[-1].tobytes(),
            "moveLeft": move_left[0].tobytes() == move_left[-1].tobytes(),
        },
    }
    (OUTPUT / "audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(audit, ensure_ascii=False))


if __name__ == "__main__":
    main()
