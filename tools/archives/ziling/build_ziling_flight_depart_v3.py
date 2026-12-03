from __future__ import annotations

import hashlib
import json
import math
import random
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont


ROOT = Path(__file__).resolve().parents[3]
GATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "quality-gate-v3"
FRAME_ROOT = GATE / "runtime-frames"
OUTPUT = GATE / "flight-depart-review-v3"
CELL = (192, 208)
SCALE = 4
DURATIONS = [220, 130, 150, 280, 150, 130, 260, 160, 180, 300]


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def load_action(action: str, count: int) -> list[Image.Image]:
    paths = sorted((FRAME_ROOT / action).glob("*.png"))
    if len(paths) != count:
        raise ValueError(f"{action}: expected {count} approved frames, found {len(paths)}")
    return [Image.open(path).convert("RGBA") for path in paths]


def shift(image: Image.Image, y: int) -> Image.Image:
    result = Image.new("RGBA", CELL, (0, 0, 0, 0))
    result.alpha_composite(image, (0, y))
    return result


def wind_layer(amount: float, phase: int) -> Image.Image:
    """Draw restrained vertical wind under the character, never a spell aura."""

    size = (CELL[0] * SCALE, CELL[1] * SCALE)
    sharp = Image.new("RGBA", size, (0, 0, 0, 0))
    diffuse = Image.new("RGBA", size, (0, 0, 0, 0))
    sharp_draw = ImageDraw.Draw(sharp)
    diffuse_draw = ImageDraw.Draw(diffuse)
    rng = random.Random(7900 + phase)
    palette = ((111, 86, 224), (157, 115, 244), (105, 143, 235), (211, 190, 255))

    # Two broken elliptical arcs under the feet read as wind pressure. They are
    # intentionally incomplete so the effect cannot look like a magic circle.
    for arc_index, (rx, ry, y, start, end) in enumerate(
        ((31, 6, 196, 190, 345), (25, 5, 198, 12, 162), (19, 4, 194, 205, 326))
    ):
        color = palette[(arc_index + phase) % len(palette)]
        box = (
            (96 - rx) * SCALE,
            (y - ry) * SCALE,
            (96 + rx) * SCALE,
            (y + ry) * SCALE,
        )
        sharp_draw.arc(
            box,
            start=start + phase * 9,
            end=end + phase * 9,
            fill=(*color, round((65 + arc_index * 17) * amount)),
            width=max(2, round((0.8 + 0.35 * amount) * SCALE)),
        )

    # Narrow rising threads stay around the outside of the body and below the
    # skirt. The approved character is composited afterwards, preventing a
    # second translucent silhouette.
    for index, base_x in enumerate((50, 61, 78, 113, 131, 143)):
        points = []
        top_y = rng.randint(145, 169)
        for step in range(18):
            t = step / 17
            x = base_x + math.sin(t * math.pi * 1.4 + index + phase * 0.7) * (2.0 + amount * 2.5)
            y = 201 - (201 - top_y) * t
            points.append((round(x * SCALE), round(y * SCALE)))
        color = palette[(index + phase) % len(palette)]
        diffuse_draw.line(
            points,
            fill=(*color, round(rng.randint(24, 48) * amount)),
            width=max(2, round((0.7 + amount * 0.65) * SCALE)),
            joint="curve",
        )

    for _ in range(7):
        x = rng.randint(57, 136)
        y = rng.randint(169, 200)
        radius = rng.choice((2, 2, 3)) * SCALE / 2
        color = rng.choice(palette)
        sharp_draw.ellipse(
            (x * SCALE - radius, y * SCALE - radius, x * SCALE + radius, y * SCALE + radius),
            fill=(*color, round(rng.randint(45, 90) * amount)),
        )

    diffuse = diffuse.filter(ImageFilter.GaussianBlur(2.0 * SCALE))
    sharp = sharp.filter(ImageFilter.GaussianBlur(0.38 * SCALE))
    diffuse = diffuse.resize(CELL, Image.Resampling.LANCZOS)
    sharp = sharp.resize(CELL, Image.Resampling.LANCZOS)
    result = Image.new("RGBA", CELL, (0, 0, 0, 0))
    result.alpha_composite(diffuse)
    result.alpha_composite(sharp)
    # Fade the last few rows instead of allowing a blurred arc to terminate at
    # the canvas edge. Then force the final two rows fully transparent so the
    # runtime cell has measurable breathing room on every side.
    alpha = np.asarray(result.getchannel("A"), dtype=np.uint8).copy()
    alpha[203] = np.rint(alpha[203] * 0.65).astype(np.uint8)
    alpha[204] = np.rint(alpha[204] * 0.35).astype(np.uint8)
    alpha[205:] = 0
    result.putalpha(Image.fromarray(alpha, "L"))
    return result


def with_wind(source: Image.Image, *, y: int, amount: float, phase: int) -> Image.Image:
    character = shift(source, y)
    result = wind_layer(amount, phase)
    result.alpha_composite(character)
    return result


def checker() -> Image.Image:
    result = Image.new("RGBA", CELL, (36, 35, 40, 255))
    draw = ImageDraw.Draw(result)
    for y in range(0, CELL[1], 8):
        for x in range(0, CELL[0], 8):
            color = (36, 35, 40, 255) if (x // 8 + y // 8) % 2 == 0 else (79, 77, 85, 255)
            draw.rectangle((x, y, x + 7, y + 7), fill=color)
    return result


def build_review(frames: list[Image.Image], *, dark: bool) -> Image.Image:
    scale = 4
    columns = 5
    label_height = 40
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    board = Image.new("RGB", (columns * tile_width, 2 * tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    label_font = font(18)
    hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
    for index, frame in enumerate(frames):
        left = (index % columns) * tile_width
        top = (index // columns) * tile_height
        duplicate = next((prior for prior in range(index) if hashes[prior] == hashes[index]), None)
        suffix = f" = f{duplicate:02d}" if duplicate is not None else " unique"
        draw.text((left + 8, top + 8), f"flightDepart f{index:02d}{suffix}", font=label_font, fill=(245, 243, 248))
        background = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
        background.alpha_composite(frame)
        rendered = background.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST)
        board.paste(rendered, (left, top + label_height))
    return board


def opaque_shifted_source_matches(frame: Image.Image, source: Image.Image, y: int) -> bool:
    shifted = shift(source, y)
    frame_data = np.asarray(frame, dtype=np.uint8)
    source_data = np.asarray(shifted, dtype=np.uint8)
    opaque = source_data[..., 3] == 255
    return bool(
        np.array_equal(frame_data[..., :3][opaque], source_data[..., :3][opaque])
        and np.array_equal(frame_data[..., 3][opaque], source_data[..., 3][opaque])
    )


def main() -> None:
    salute = load_action("handSalute", 8)
    sleeve = load_action("sleeveSettle", 10)
    # The motion follows the episode-79 beat: low clasp -> formal salute ->
    # release -> sleeves catch the wind -> brief lift -> controlled landing.
    source_plan = [
        (sleeve[0], 0, 0.0, 0, "locked neutral"),
        (salute[1], 0, 0.0, 0, "approved salute transition"),
        (salute[2], 0, 0.0, 0, "approved salute transition"),
        (salute[4], 0, 0.0, 0, "approved formal clasp"),
        (salute[2], 0, 0.24, 0, "salute release and first wind"),
        (salute[1], -1, 0.48, 1, "weight leaves the ground"),
        (sleeve[2], -3, 1.0, 2, "maximum sleeve lift and airborne apex"),
        (sleeve[1], -1, 0.42, 3, "controlled descent"),
        (sleeve[0], 0, 0.0, 0, "landed neutral"),
        (sleeve[0], 0, 0.0, 0, "closed neutral endpoint"),
    ]
    frames = [
        source.copy() if amount == 0 else with_wind(source, y=y, amount=amount, phase=phase)
        for source, y, amount, phase, _ in source_plan
    ]
    if frames[0].tobytes() != frames[-1].tobytes():
        raise ValueError("flightDepart entry and exit are not identical")
    if any(frame.getchannel("A").getpixel(point) for frame in frames for point in ((0, 0), (191, 0), (0, 207), (191, 207))):
        raise ValueError("flightDepart has a non-transparent canvas corner")
    identity_checks = [
        opaque_shifted_source_matches(frame, source, y)
        for frame, (source, y, _, _, _) in zip(frames, source_plan)
    ]
    if not all(identity_checks):
        raise ValueError(f"flightDepart changed opaque approved character pixels: {identity_checks}")

    action_dir = FRAME_ROOT / "flightDepart"
    action_dir.mkdir(parents=True, exist_ok=True)
    for index, frame in enumerate(frames):
        frame.save(action_dir / f"{index:02d}.png", optimize=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    frames[0].save(
        OUTPUT / "flight-depart-animation-v3.webp",
        save_all=True,
        append_images=frames[1:],
        duration=DURATIONS,
        loop=0,
        lossless=True,
        method=6,
    )
    build_review(frames, dark=False).save(OUTPUT / "ziling-flight-depart-light-review-v3.jpg", quality=98, subsampling=0)
    build_review(frames, dark=True).save(OUTPUT / "ziling-flight-depart-edge-review-v3.png", optimize=True)

    hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
    report = {
        "sourceMethod": "approved handSalute and sleeveSettle character pixels plus procedural wind behind character",
        "episodeBasis": "episode 79 formal salute at about 13:31 and group lift-off after about 13:48",
        "rejectedImageGenerationCandidates": 2,
        "rejectionReasons": [
            "candidate 1 widened the skirt and enlarged the hair ornament",
            "candidate 2 still widened the skirt, raised the crown, and introduced a ballet-like foot pose",
        ],
        "frameCount": len(frames),
        "uniquePixelFrames": len(set(hashes)),
        "durationsMs": DURATIONS,
        "durationMs": sum(DURATIONS),
        "verticalOffsetsPixels": [entry[1] for entry in source_plan],
        "maximumLiftPixels": 3,
        "entryExitExactMatch": frames[0].tobytes() == frames[-1].tobytes(),
        "allOpaqueCharacterPixelsMatchApprovedSources": all(identity_checks),
        "frames": [
            {
                "frame": index,
                "beat": source_plan[index][4],
                "verticalOffsetPixels": source_plan[index][1],
                "windAmount": source_plan[index][2],
                "sha256": digest,
                "alphaBox": frame.getchannel("A").getbbox(),
                "cornerAlpha": [frame.getpixel(point)[3] for point in ((0, 0), (191, 0), (0, 207), (191, 207))],
                "opaqueCharacterPixelsMatchApprovedSource": identity_checks[index],
            }
            for index, (frame, digest) in enumerate(zip(frames, hashes))
        ],
    }
    (OUTPUT / "flight-depart-audit-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({key: report[key] for key in ("frameCount", "uniquePixelFrames", "durationMs", "maximumLiftPixels", "entryExitExactMatch", "allOpaqueCharacterPixelsMatchApprovedSources")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
