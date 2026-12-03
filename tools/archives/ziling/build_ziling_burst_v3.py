from __future__ import annotations

import hashlib
import json
import math
import random
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont


ROOT = Path(__file__).resolve().parents[3]
GATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "quality-gate-v3"
FRAME_ROOT = GATE / "runtime-frames"
OUTPUT = GATE / "burst-review-v3"
CELL = (192, 208)
SCALE = 4
DURATIONS = [130, 110, 90, 120, 120, 120, 120, 100, 130, 160]


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def load_move(action: str) -> list[Image.Image]:
    paths = sorted((FRAME_ROOT / action).glob("*.png"))
    if len(paths) != 8:
        raise ValueError(f"{action}: expected 8 approved movement frames, found {len(paths)}")
    return [Image.open(path).convert("RGBA") for path in paths]


def colored_mask(mask: Image.Image, color: tuple[int, int, int], alpha_ratio: float = 1.0) -> Image.Image:
    alpha = mask.point(lambda value: round(value * alpha_ratio))
    result = Image.new("RGBA", mask.size, (*color, 0))
    result.putalpha(alpha)
    return result


def shift(image: Image.Image, x: int = 0, y: int = 0) -> Image.Image:
    result = Image.new("RGBA", image.size, (0, 0, 0, 0))
    result.alpha_composite(image, (x, y))
    return result


def guarded_effect(effect: Image.Image, margin: int = 3) -> Image.Image:
    """Feather only generated light before the cell edge to avoid hard clipping."""

    guard = Image.new("L", CELL, 0)
    ImageDraw.Draw(guard).rectangle((margin, margin, CELL[0] - 1 - margin, CELL[1] - 1 - margin), fill=255)
    guard = guard.filter(ImageFilter.GaussianBlur(1.3))
    alpha = ImageChops.multiply(effect.getchannel("A"), guard)
    result = effect.copy()
    result.putalpha(alpha)
    return result


def aura_character(source: Image.Image, *, direction: int, amount: float, seed: int) -> Image.Image:
    """Keep the approved character opaque and place non-character violet mist behind it."""

    alpha = source.getchannel("A")
    canvas = Image.new("RGBA", CELL, (0, 0, 0, 0))
    trail_direction = -direction
    layers = (
        ((91, 65, 224), 8 + round(10 * amount), 7.0, 0.22 * amount),
        ((154, 86, 246), 4 + round(6 * amount), 4.2, 0.30 * amount),
        ((208, 173, 255), 1 + round(3 * amount), 2.0, 0.25 * amount),
    )
    for color, distance, blur, opacity in layers:
        mist = alpha.filter(ImageFilter.GaussianBlur(blur))
        glow = colored_mask(mist, color, opacity)
        canvas.alpha_composite(shift(glow, x=trail_direction * distance))

    # A few curved veil-like wisps give motion without drawing duplicate bodies.
    rng = random.Random(seed)
    line_layer = Image.new("RGBA", (CELL[0] * SCALE, CELL[1] * SCALE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(line_layer)
    head_x = 125 if direction > 0 else 67
    tail_x = 20 if direction > 0 else 172
    for offset in (-42, -25, -9, 12, 31, 45):
        points = []
        for step in range(18):
            t = step / 17
            x = tail_x + (head_x - tail_x) * t
            y = 104 + offset * (0.72 + 0.28 * t) + math.sin(t * math.pi * 2 + offset) * (3 + 4 * amount)
            points.append((round(x * SCALE), round(y * SCALE)))
        color = rng.choice(((127, 78, 241), (174, 105, 252), (115, 132, 250), (211, 181, 255)))
        width = max(1, round((0.7 + amount * 1.5) * SCALE))
        draw.line(points, fill=(*color, round(95 * amount)), width=width, joint="curve")
    line_layer = line_layer.filter(ImageFilter.GaussianBlur(0.8 * SCALE))
    line_layer = line_layer.resize(CELL, Image.Resampling.LANCZOS)
    canvas.alpha_composite(guarded_effect(line_layer))

    # The approved source is composited last. Its fully opaque pixels remain
    # byte-for-byte unchanged, unlike the rejected translucent-body method.
    canvas.alpha_composite(source)
    return canvas


def abstract_comet(*, direction: int, phase: int) -> Image.Image:
    rng = random.Random(9821 + direction * 101 + phase)
    size = (CELL[0] * SCALE, CELL[1] * SCALE)
    diffuse = Image.new("RGBA", size, (0, 0, 0, 0))
    sharp = Image.new("RGBA", size, (0, 0, 0, 0))
    diffuse_draw = ImageDraw.Draw(diffuse)
    sharp_draw = ImageDraw.Draw(sharp)

    head_x = 126 if direction > 0 else 66
    tail_x = 19 if direction > 0 else 173
    phase_y = (0, -3, 2)[phase]
    spread = (1.12, 0.92, 0.78)[phase]
    palette = (
        (91, 69, 230),
        (132, 78, 242),
        (171, 105, 253),
        (115, 135, 255),
        (219, 187, 255),
    )

    # Broad, translucent silk ribbons form the body of the escape light.
    for ribbon in range(15):
        offset = rng.uniform(-43, 43) * spread
        amplitude = rng.uniform(3.0, 10.0)
        frequency = rng.uniform(0.7, 1.5)
        points = []
        for step in range(28):
            t = step / 27
            x = tail_x + (head_x - tail_x) * t
            envelope = 0.34 + 0.66 * t
            y = 103 + phase_y + offset * envelope + math.sin(t * math.pi * frequency + ribbon) * amplitude * (1 - 0.35 * t)
            points.append((round(x * SCALE), round(y * SCALE)))
        color = palette[ribbon % len(palette)]
        width = round(rng.uniform(2.0, 6.2) * SCALE)
        diffuse_draw.line(points, fill=(*color, rng.randint(75, 145)), width=width, joint="curve")

    # A compact bright core reads as speed rather than a duplicated character.
    core_y = 103 + phase_y
    core_rx = (34, 30, 27)[phase]
    core_ry = (25, 22, 19)[phase]
    sharp_draw.ellipse(
        (
            (head_x - core_rx) * SCALE,
            (core_y - core_ry) * SCALE,
            (head_x + core_rx) * SCALE,
            (core_y + core_ry) * SCALE,
        ),
        fill=(202, 160, 255, 165),
    )
    sharp_draw.ellipse(
        (
            (head_x - core_rx * 0.58) * SCALE,
            (core_y - core_ry * 0.42) * SCALE,
            (head_x + core_rx * 0.58) * SCALE,
            (core_y + core_ry * 0.42) * SCALE,
        ),
        fill=(239, 224, 255, 220),
    )
    core_start = (tail_x + (head_x - tail_x) * 0.30) * SCALE
    sharp_draw.line(
        ((core_start, core_y * SCALE), ((head_x + direction * 18) * SCALE, core_y * SCALE)),
        fill=(247, 239, 255, 225),
        width=round(1.8 * SCALE),
    )

    # Sparse particles stay behind the head, reinforcing one direction.
    for _ in range(18):
        t = rng.uniform(0.02, 0.78)
        x = tail_x + (head_x - tail_x) * t
        y = core_y + rng.uniform(-38, 38) * (0.4 + 0.6 * t)
        radius = rng.uniform(0.5, 1.5) * SCALE
        color = rng.choice(palette)
        sharp_draw.ellipse(
            (x * SCALE - radius, y * SCALE - radius, x * SCALE + radius, y * SCALE + radius),
            fill=(*color, rng.randint(70, 165)),
        )

    diffuse = diffuse.filter(ImageFilter.GaussianBlur((2.7 + phase * 0.4) * SCALE))
    sharp = sharp.filter(ImageFilter.GaussianBlur(0.55 * SCALE))
    diffuse = diffuse.resize(CELL, Image.Resampling.LANCZOS)
    sharp = sharp.resize(CELL, Image.Resampling.LANCZOS)
    result = Image.new("RGBA", CELL, (0, 0, 0, 0))
    result.alpha_composite(guarded_effect(diffuse))
    result.alpha_composite(guarded_effect(sharp))
    return result


def load_authored_effects(direction: int) -> list[Image.Image]:
    label = "right" if direction > 0 else "left"
    paths = [GATE / "burst-effects-v3" / f"{label}-{index:02d}.png" for index in range(3)]
    missing = [str(path) for path in paths if not path.exists()]
    if missing:
        raise FileNotFoundError(f"missing authored burst effect donors: {missing}")
    return [Image.open(path).convert("RGBA") for path in paths]


def build_action(move: list[Image.Image], direction: int) -> list[Image.Image]:
    effects = load_authored_effects(direction)
    frames = [
        move[0].copy(),
        aura_character(move[1], direction=direction, amount=0.34, seed=101 + direction),
        aura_character(move[2], direction=direction, amount=0.66, seed=202 + direction),
        aura_character(move[3], direction=direction, amount=1.00, seed=303 + direction),
        effects[0],
        effects[1],
        effects[2],
        aura_character(move[5], direction=direction, amount=0.78, seed=707 + direction),
        aura_character(move[6], direction=direction, amount=0.36, seed=808 + direction),
        move[7].copy(),
    ]
    # Approved movement loops already close exactly, so the burst enters and
    # exits on the same clean boundary pose.
    if frames[0].tobytes() != frames[-1].tobytes():
        raise ValueError("burst entry and exit movement boundaries do not match")
    return frames


def checker() -> Image.Image:
    result = Image.new("RGBA", CELL, (36, 35, 40, 255))
    draw = ImageDraw.Draw(result)
    for y in range(0, CELL[1], 8):
        for x in range(0, CELL[0], 8):
            color = (36, 35, 40, 255) if (x // 8 + y // 8) % 2 == 0 else (79, 77, 85, 255)
            draw.rectangle((x, y, x + 7, y + 7), fill=color)
    return result


def build_review(actions: dict[str, list[Image.Image]], *, dark: bool) -> Image.Image:
    scale = 3
    label_height = 40
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    sheet = Image.new("RGB", (10 * tile_width, len(actions) * tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(sheet)
    label_font = font(18)
    for action_row, (action, frames) in enumerate(actions.items()):
        top = action_row * tile_height
        for index, frame in enumerate(frames):
            left = index * tile_width
            marker = " travel" if 3 <= index <= 7 else ""
            draw.text((left + 7, top + 8), f"{action} f{index:02d}{marker}", font=label_font, fill=(245, 243, 248))
            background = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
            background.alpha_composite(frame)
            rendered = background.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST)
            sheet.paste(rendered, (left, top + label_height))
    return sheet


def opaque_source_matches(frame: Image.Image, source: Image.Image) -> bool:
    frame_data = np.asarray(frame, dtype=np.uint8)
    source_data = np.asarray(source, dtype=np.uint8)
    opaque = source_data[..., 3] == 255
    return bool(np.array_equal(frame_data[..., :3][opaque], source_data[..., :3][opaque]))


def save_animation(frames: list[Image.Image], path: Path) -> None:
    frames[0].save(
        path,
        save_all=True,
        append_images=frames[1:],
        duration=DURATIONS,
        loop=0,
        lossless=True,
        method=6,
    )


def main() -> None:
    moves = {"burstRight": load_move("moveRight"), "burstLeft": load_move("moveLeft")}
    actions = {
        "burstRight": build_action(moves["burstRight"], 1),
        "burstLeft": build_action(moves["burstLeft"], -1),
    }
    OUTPUT.mkdir(parents=True, exist_ok=True)
    records: dict[str, object] = {}
    source_indices = (0, 1, 2, 3, None, None, None, 5, 6, 7)
    for action, frames in actions.items():
        action_dir = FRAME_ROOT / action
        action_dir.mkdir(parents=True, exist_ok=True)
        hashes: set[str] = set()
        frame_records = []
        for index, frame in enumerate(frames):
            frame.save(action_dir / f"{index:02d}.png", optimize=True)
            digest = hashlib.sha256(frame.tobytes()).hexdigest()
            hashes.add(digest)
            alpha = frame.getchannel("A")
            corners = [alpha.getpixel(point) for point in ((0, 0), (191, 0), (0, 207), (191, 207))]
            source_index = source_indices[index]
            source_match = None
            if source_index is not None:
                source_match = opaque_source_matches(frame, moves[action][source_index])
            frame_records.append(
                {
                    "frame": index,
                    "sha256": digest,
                    "alphaBox": alpha.getbbox(),
                    "cornerAlpha": corners,
                    "opaqueApprovedSourcePixelsMatch": source_match,
                }
            )
        save_animation(frames, OUTPUT / f"{action}-animation-v3.webp")
        records[action] = {
            "frameCount": len(frames),
            "uniquePixelFrames": len(hashes),
            "durationMs": sum(DURATIONS),
            "entryExitExactMatch": frames[0].tobytes() == frames[-1].tobytes(),
            "allCornersTransparent": all(not any(record["cornerAlpha"]) for record in frame_records),
            "allOpaqueApprovedSourcePixelsMatch": all(
                record["opaqueApprovedSourcePixelsMatch"] is not False for record in frame_records
            ),
            "frames": frame_records,
        }

    build_review(actions, dark=False).save(OUTPUT / "ziling-burst-light-review-v3.jpg", quality=98, subsampling=0)
    build_review(actions, dark=True).save(OUTPUT / "ziling-burst-edge-review-v3.png", optimize=True)
    report = {
        "method": "approved opaque movement figures plus procedural non-character violet mist and authored effect-only escape-light donors",
        "durationsMs": DURATIONS,
        "travelFramesInclusive": [3, 7],
        "actions": records,
    }
    (OUTPUT / "burst-audit-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                action: {
                    "frameCount": record["frameCount"],
                    "uniquePixelFrames": record["uniquePixelFrames"],
                    "entryExitExactMatch": record["entryExitExactMatch"],
                    "allCornersTransparent": record["allCornersTransparent"],
                    "allOpaqueApprovedSourcePixelsMatch": record["allOpaqueApprovedSourcePixelsMatch"],
                }
                for action, record in records.items()
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
