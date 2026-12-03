from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
MASTER_PATH = ASSET / "identity-master-v4" / "ziling-main-neutral-192x208-v4a.png"
GATE = ASSET / "quality-gate-v3"
CENTRE_DONOR_PATH = GATE / "gaze-donors-v3" / "normalized-192x208" / "08-centre.png"
FRAME_ROOT = GATE / "runtime-frames" / "gaze"
REVIEW = GATE / "gaze-review-v3"
CELL = (192, 208)
FRAME_COUNT = 64
UPSCALE = 8

# These are deliberately tight, opaque face patches. The displacement field is
# zero at every patch edge, and the audit below rejects any changed pixel outside
# their union. Coordinates were read from the v4a runtime-size master.
EYES = (
    {
        "name": "viewerLeft",
        "box": (67, 48, 97, 62),
        "centre": (85.4, 54.7),
        "radius": (9.0, 4.5),
    },
    {
        "name": "viewerRight",
        "box": (95, 48, 125, 62),
        "centre": (107.6, 54.7),
        "radius": (9.0, 4.5),
    },
)


def _eye_donor_base(master: Image.Image, donor: Image.Image) -> Image.Image:
    """Transplant only the authored eyes, keeping the v4a face and veil."""

    mask = Image.new("L", CELL, 0)
    draw = ImageDraw.Draw(mask)
    # Tight ellipses cover both old eyelid traces and the complete donor eyes,
    # without borrowing the donor eyebrows, nose bridge, hair, or veil motif.
    draw.ellipse((67, 49, 97, 60), fill=255)
    draw.ellipse((95, 49, 125, 60), fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(0.85))
    result = Image.composite(donor, master, mask)
    result.putalpha(master.getchannel("A"))
    return result


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def _warp_eye(
    frame: Image.Image,
    *,
    box: tuple[int, int, int, int],
    centre: tuple[float, float],
    radius: tuple[float, float],
    dx: float,
    dy: float,
) -> Image.Image:
    """Move the eye interior while leaving the authored eyelid boundary fixed."""

    left, top, right, bottom = box
    crop = np.asarray(frame.crop(box), dtype=np.uint8)
    source = cv2.resize(
        crop,
        ((right - left) * UPSCALE, (bottom - top) * UPSCALE),
        interpolation=cv2.INTER_CUBIC,
    )
    height, width = source.shape[:2]
    yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
    centre_x = (centre[0] - left) * UPSCALE
    centre_y = (centre[1] - top) * UPSCALE
    radius_x = radius[0] * UPSCALE
    radius_y = radius[1] * UPSCALE
    distance = np.sqrt(((xx - centre_x) / radius_x) ** 2 + ((yy - centre_y) / radius_y) ** 2)

    # A raised-cosine bump makes the iris move almost rigidly at its centre,
    # then eases to exactly zero before the eyelid and patch boundary.
    weight = np.zeros_like(distance, dtype=np.float32)
    inside = distance < 1.0
    weight[inside] = np.cos(distance[inside] * math.pi / 2.0) ** 2
    map_x = xx - dx * UPSCALE * weight
    map_y = yy - dy * UPSCALE * weight
    warped = cv2.remap(
        source,
        map_x,
        map_y,
        interpolation=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REFLECT_101,
    )

    # Keep the warped result fully active around the pupil, then feather it to
    # the untouched authored patch. This avoids both seams and a second pupil.
    blend = np.zeros_like(distance, dtype=np.float32)
    blend[distance <= 0.72] = 1.0
    taper = (distance > 0.72) & (distance < 1.0)
    blend[taper] = 0.5 + 0.5 * np.cos((distance[taper] - 0.72) / 0.28 * math.pi)
    blended = warped.astype(np.float32) * blend[..., None] + source.astype(np.float32) * (1.0 - blend[..., None])
    blended = np.clip(np.rint(blended), 0, 255).astype(np.uint8)
    reduced = cv2.resize(blended, (right - left, bottom - top), interpolation=cv2.INTER_LANCZOS4)

    result = frame.copy()
    result.paste(Image.fromarray(reduced, "RGBA"), (left, top))
    # The master is authoritative for alpha; gaze changes colour only.
    result.putalpha(frame.getchannel("A"))
    return result


def make_frame(master: Image.Image, angle: float) -> Image.Image:
    radians = math.radians(angle)
    # Screen-space angle: zero points up and increases clockwise.
    dx = math.sin(radians) * 2.85
    dy = -math.cos(radians) * 1.72
    result = master.copy()
    for eye in EYES:
        result = _warp_eye(
            result,
            box=eye["box"],
            centre=eye["centre"],
            radius=eye["radius"],
            dx=dx,
            dy=dy,
        )
    return result


def changed_pixel_records(master: Image.Image, frames: list[Image.Image]) -> list[dict[str, object]]:
    allowed = Image.new("1", CELL, 0)
    draw = ImageDraw.Draw(allowed)
    for eye in EYES:
        left, top, right, bottom = eye["box"]
        draw.rectangle((left, top, right - 1, bottom - 1), fill=1)

    records: list[dict[str, object]] = []
    master_data = np.asarray(master, dtype=np.uint8)
    allowed_data = np.asarray(allowed, dtype=bool)
    for index, frame in enumerate(frames):
        frame_data = np.asarray(frame, dtype=np.uint8)
        changed = np.any(frame_data != master_data, axis=2)
        outside = changed & ~allowed_data
        if np.any(outside):
            ys, xs = np.where(outside)
            raise ValueError(
                f"gaze f{index:02d}: {len(xs)} pixels changed outside the eye patches; "
                f"first=({xs[0]}, {ys[0]})"
            )
        difference = ImageChops.difference(master, frame)
        records.append(
            {
                "frame": index,
                "angleDegrees": index * 360.0 / FRAME_COUNT,
                "sha256": hashlib.sha256(frame.tobytes()).hexdigest(),
                "changedPixels": int(np.count_nonzero(changed)),
                "changedPixelsOutsideEyePatches": int(np.count_nonzero(outside)),
                "changedBoundingBox": difference.getbbox(),
                "alphaMatchesMaster": frame.getchannel("A").tobytes() == master.getchannel("A").tobytes(),
            }
        )
    return records


def composite(frame: Image.Image, color: tuple[int, int, int] = (230, 229, 234)) -> Image.Image:
    canvas = Image.new("RGBA", CELL, (*color, 255))
    canvas.alpha_composite(frame)
    return canvas.convert("RGB")


def build_eye_board(frames: list[Image.Image]) -> Image.Image:
    crop_box = (64, 44, 130, 72)
    scale = 6
    columns = 8
    label_height = 30
    crop_width = crop_box[2] - crop_box[0]
    crop_height = crop_box[3] - crop_box[1]
    tile_width = crop_width * scale
    tile_height = label_height + crop_height * scale
    rows = math.ceil(len(frames) / columns)
    board = Image.new("RGB", (columns * tile_width, rows * tile_height), (230, 229, 234))
    draw = ImageDraw.Draw(board)
    label_font = font(16)
    for index, frame in enumerate(frames):
        x = (index % columns) * tile_width
        y = (index // columns) * tile_height
        draw.text(
            (x + 6, y + 5),
            f"f{index:02d}  {index * 360.0 / FRAME_COUNT:06.2f} deg",
            font=label_font,
            fill=(33, 30, 39),
        )
        crop = composite(frame).crop(crop_box).resize(
            (crop_width * scale, crop_height * scale), Image.Resampling.NEAREST
        )
        board.paste(crop, (x, y + label_height))
    return board


def build_full_body_board(frames: list[Image.Image]) -> Image.Image:
    selected = list(range(0, FRAME_COUNT, 4))
    scale = 3
    columns = 8
    label_height = 34
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    board = Image.new("RGB", (columns * tile_width, 2 * tile_height), (230, 229, 234))
    draw = ImageDraw.Draw(board)
    label_font = font(17)
    for cell_index, frame_index in enumerate(selected):
        x = (cell_index % columns) * tile_width
        y = (cell_index // columns) * tile_height
        draw.text(
            (x + 7, y + 6),
            f"f{frame_index:02d} / {frame_index * 360.0 / FRAME_COUNT:g} deg",
            font=label_font,
            fill=(33, 30, 39),
        )
        rendered = composite(frames[frame_index]).resize(
            (CELL[0] * scale, CELL[1] * scale), Image.Resampling.NEAREST
        )
        board.paste(rendered, (x, y + label_height))
    return board


def build_cardinal_eye_board(gaze_base: Image.Image, frames: list[Image.Image]) -> Image.Image:
    crop_box = (64, 46, 128, 64)
    indices = (None, 0, 16, 32, 48)
    labels = ("centre base", "0 up", "16 right", "32 down", "48 left")
    scale = 20
    label_height = 48
    crop_width = crop_box[2] - crop_box[0]
    crop_height = crop_box[3] - crop_box[1]
    tile_width = crop_width * scale
    tile_height = label_height + crop_height * scale
    board = Image.new("RGB", (len(indices) * tile_width, tile_height), (230, 229, 234))
    draw = ImageDraw.Draw(board)
    label_font = font(26)
    for column, (index, label) in enumerate(zip(indices, labels)):
        frame = gaze_base if index is None else frames[index]
        left = column * tile_width
        draw.text((left + 10, 8), label, font=label_font, fill=(33, 30, 39))
        crop = composite(frame).crop(crop_box).resize(
            (crop_width * scale, crop_height * scale), Image.Resampling.NEAREST
        )
        board.paste(crop, (left, label_height))
    return board


def main() -> None:
    FRAME_ROOT.mkdir(parents=True, exist_ok=True)
    REVIEW.mkdir(parents=True, exist_ok=True)
    master = Image.open(MASTER_PATH).convert("RGBA")
    donor = Image.open(CENTRE_DONOR_PATH).convert("RGBA")
    if master.size != CELL:
        raise ValueError(f"expected {CELL} master, got {master.size}")
    if donor.size != CELL:
        raise ValueError(f"expected {CELL} centre donor, got {donor.size}")
    gaze_base = _eye_donor_base(master, donor)
    gaze_base.save(REVIEW / "ziling-gaze-open-eye-base-v3.png", optimize=True)
    frames = [make_frame(gaze_base, index * 360.0 / FRAME_COUNT) for index in range(FRAME_COUNT)]
    records = changed_pixel_records(gaze_base, frames)
    unique = len({record["sha256"] for record in records})
    if unique != FRAME_COUNT:
        raise ValueError(f"expected {FRAME_COUNT} unique gaze frames, got {unique}")
    if not all(record["alphaMatchesMaster"] for record in records):
        raise ValueError("one or more gaze frames changed the master alpha")

    for index, frame in enumerate(frames):
        frame.save(FRAME_ROOT / f"{index:02d}.png", optimize=True)
    build_eye_board(frames).save(REVIEW / "ziling-gaze-64-eye-review-v3.png", optimize=True)
    build_full_body_board(frames).save(
        REVIEW / "ziling-gaze-16-direction-fullbody-review-v3.jpg",
        quality=98,
        subsampling=0,
    )
    build_cardinal_eye_board(gaze_base, frames).save(
        REVIEW / "ziling-gaze-cardinal-eye-pixel-review-v3.png",
        optimize=True,
    )

    report = {
        "sourceMaster": str(MASTER_PATH.relative_to(ROOT)),
        "centreEyeDonor": str(CENTRE_DONOR_PATH.relative_to(ROOT)),
        "gazeBase": str((REVIEW / "ziling-gaze-open-eye-base-v3.png").relative_to(ROOT)),
        "frameCount": len(frames),
        "uniquePixelFrames": unique,
        "directionContract": "0 degrees points up; angles increase clockwise",
        "angleStepDegrees": 360.0 / FRAME_COUNT,
        "maximumDisplacementPixels": {"horizontal": 2.85, "vertical": 1.72},
        "eyePatches": list(EYES),
        "allAlphaMatchesMaster": all(record["alphaMatchesMaster"] for record in records),
        "allChangedPixelsInsideEyePatches": all(
            record["changedPixelsOutsideEyePatches"] == 0 for record in records
        ),
        "frames": records,
    }
    (REVIEW / "gaze-audit-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "frameCount": len(frames),
                "uniquePixelFrames": unique,
                "allAlphaMatchesMaster": report["allAlphaMatchesMaster"],
                "allChangedPixelsInsideEyePatches": report["allChangedPixelsInsideEyePatches"],
                "minimumChangedPixels": min(record["changedPixels"] for record in records),
                "maximumChangedPixels": max(record["changedPixels"] for record in records),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
