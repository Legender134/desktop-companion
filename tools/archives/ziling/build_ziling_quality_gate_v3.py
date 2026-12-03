from __future__ import annotations

import hashlib
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
SOURCE = ASSET / "quality-gate-v3" / "sources"
OUTPUT = ASSET / "quality-gate-v3"
CELL = (192, 208)
FOOTLINE = 202


def font(size: int) -> ImageFont.ImageFont:
    for candidate in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if candidate.exists():
            return ImageFont.truetype(str(candidate), size)
    return ImageFont.load_default()


def trim(image: Image.Image, padding: int = 0) -> Image.Image:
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


def visible_spans(image: Image.Image, minimum_width: int = 20) -> list[tuple[int, int]]:
    alpha = image.getchannel("A")
    occupied = [alpha.crop((x, 0, x + 1, image.height)).getbbox() is not None for x in range(image.width)]
    spans: list[tuple[int, int]] = []
    start: int | None = None
    for x, visible in enumerate((*occupied, False)):
        if visible and start is None:
            start = x
        elif not visible and start is not None:
            if x - start >= minimum_width:
                spans.append((start, x))
            start = None
    return spans


def split_poses(path: Path, expected: int) -> list[Image.Image]:
    image = Image.open(path).convert("RGBA")
    alpha = image.getchannel("A")
    spans = visible_spans(image)
    if len(spans) != expected:
        raise ValueError(f"{path}: expected {expected} poses, found {len(spans)}")
    poses: list[Image.Image] = []
    for left, right in spans:
        local = alpha.crop((left, 0, right, image.height)).getbbox()
        if local is None:
            raise ValueError(f"{path}: empty span")
        box = (left + local[0], local[1], left + local[2], local[3])
        poses.append(image.crop(box))
    return poses


def split_equal_columns(path: Path, columns: int) -> list[Image.Image]:
    """Split a regular source sheet even when translucent tails cross gutters."""

    image = Image.open(path).convert("RGBA")
    poses: list[Image.Image] = []
    for column in range(columns):
        left = column * image.width // columns
        right = (column + 1) * image.width // columns
        poses.append(trim(image.crop((left, 0, right, image.height))))
    return poses


def split_flight_sheet(path: Path, columns: int) -> list[Image.Image]:
    """Split wind-blown poses without borrowing translucent neighboring tails."""

    image = Image.open(path).convert("RGBA")
    alpha = image.getchannel("A")
    spans = visible_spans(image)
    if len(spans) == columns:
        return [trim(image.crop((left, 0, right, image.height))) for left, right in spans]

    # Some adjacent translucent sleeves touch. Around each regular gutter,
    # choose the column with the fewest visible alpha pixels as the cut.
    cuts = [0]
    for index in range(1, columns):
        centre = index * image.width // columns
        radius = image.width // (columns * 5)
        candidates = range(max(cuts[-1] + 1, centre - radius), min(image.width - 1, centre + radius + 1))
        cut = min(
            candidates,
            key=lambda x: sum(value > 16 for value in alpha.crop((x, 0, x + 1, image.height)).get_flattened_data()),
        )
        cuts.append(cut)
    cuts.append(image.width)
    return [trim(image.crop((cuts[index], 0, cuts[index + 1], image.height))) for index in range(columns)]


def normalize_pose(pose: Image.Image, target_height: int = 198, max_width: int = 184) -> Image.Image:
    pose = trim(pose)
    scale = min(target_height / pose.height, max_width / pose.width)
    resized = pose.resize((round(pose.width * scale), round(pose.height * scale)), Image.Resampling.LANCZOS)
    cell = Image.new("RGBA", CELL, (0, 0, 0, 0))
    cell.alpha_composite(resized, ((CELL[0] - resized.width) // 2, FOOTLINE - resized.height))
    return cell


def place_in_bbox(pose: Image.Image, target_bbox: tuple[int, int, int, int]) -> Image.Image:
    """Place one authored pose into an exact runtime identity envelope."""

    pose = trim(pose)
    left, top, right, bottom = target_bbox
    resized = pose.resize((right - left, bottom - top), Image.Resampling.LANCZOS)
    cell = Image.new("RGBA", CELL, (0, 0, 0, 0))
    cell.alpha_composite(resized, (left, top))
    return cell


def normalize_flying(poses: list[Image.Image]) -> list[Image.Image]:
    poses = [trim(pose) for pose in poses]
    scale = min(188 / max(pose.width for pose in poses), 172 / max(pose.height for pose in poses))
    frames: list[Image.Image] = []
    for pose in poses:
        resized = pose.resize((round(pose.width * scale), round(pose.height * scale)), Image.Resampling.LANCZOS)
        cell = Image.new("RGBA", CELL, (0, 0, 0, 0))
        cell.alpha_composite(resized, ((CELL[0] - resized.width) // 2, (CELL[1] - resized.height) // 2))
        frames.append(cell)
    return frames


def alpha_blend_patch(base: Image.Image, donor: Image.Image, box: tuple[int, int, int, int], feather: float = 1.0) -> Image.Image:
    result = base.copy()
    patch = donor.crop(box)
    mask = patch.getchannel("A")
    if feather:
        mask = mask.filter(ImageFilter.GaussianBlur(feather))
    result.paste(patch, box[:2], mask)
    return result


def alpha_blend_patches(
    base: Image.Image,
    donor: Image.Image,
    boxes: tuple[tuple[int, int, int, int], ...],
    feather: float = 1.0,
) -> Image.Image:
    result = base.copy()
    for box in boxes:
        result = alpha_blend_patch(result, donor, box, feather=feather)
    return result


def replace_top_region(
    base: Image.Image,
    donor: Image.Image,
    x_range: tuple[int, int],
    solid_bottom: int,
    fade_bottom: int,
) -> Image.Image:
    """Replace a head region, clearing the old silhouette before compositing."""

    mask = Image.new("L", base.size, 0)
    pixels = mask.load()
    left, right = x_range
    for y in range(0, min(fade_bottom, base.height)):
        if y < solid_bottom:
            value = 255
        else:
            value = round(255 * (fade_bottom - y) / max(1, fade_bottom - solid_bottom))
        for x in range(max(0, left), min(base.width, right)):
            pixels[x, y] = value
    return Image.composite(donor, base, mask)


def overlay_polygon(
    base: Image.Image,
    donor: Image.Image,
    points: list[tuple[int, int]],
    feather: float = 0.7,
) -> Image.Image:
    """Overlay donor pixels only inside a local authored-motion polygon."""

    region = Image.new("L", base.size, 0)
    ImageDraw.Draw(region).polygon(points, fill=255)
    if feather:
        region = region.filter(ImageFilter.GaussianBlur(feather))
    mask = Image.new("L", base.size, 0)
    donor_alpha = donor.getchannel("A")
    mask_pixels = mask.load()
    region_pixels = region.load()
    alpha_pixels = donor_alpha.load()
    for y in range(base.height):
        for x in range(base.width):
            mask_pixels[x, y] = region_pixels[x, y] * alpha_pixels[x, y] // 255
    result = base.copy()
    result.paste(donor, (0, 0), mask)
    return result


def fit_source_to_master(source: Image.Image, master: Image.Image) -> Image.Image:
    source_box = source.getchannel("A").getbbox()
    master_box = master.getchannel("A").getbbox()
    if source_box is None or master_box is None:
        raise ValueError("empty source or master")
    sw = source_box[2] - source_box[0]
    sh = source_box[3] - source_box[1]
    mw = master_box[2] - master_box[0]
    mh = master_box[3] - master_box[1]
    scale = min(mw / sw, mh / sh)
    subject = source.crop(source_box).resize((round(sw * scale), round(sh * scale)), Image.Resampling.LANCZOS)
    fitted = Image.new("RGBA", master.size, (0, 0, 0, 0))
    x = (master.width - subject.width) // 2
    y = master_box[3] - subject.height
    fitted.alpha_composite(subject, (x, y))
    return fitted


def save_animation(frames: list[Image.Image], durations: list[int], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frames[0].save(
        path,
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=0,
        lossless=True,
        method=6,
    )


def sha256(frame: Image.Image) -> str:
    return hashlib.sha256(frame.tobytes()).hexdigest()


def materialize(actions: dict[str, list[Image.Image]]) -> None:
    root = OUTPUT / "runtime-frames"
    for action, frames in actions.items():
        action_dir = root / action
        action_dir.mkdir(parents=True, exist_ok=True)
        for index, frame in enumerate(frames):
            frame.save(action_dir / f"{index:02d}.png", optimize=True)


def checker(size: tuple[int, int], unit: int = 8) -> Image.Image:
    result = Image.new("RGBA", size, (37, 36, 42, 255))
    draw = ImageDraw.Draw(result)
    for y in range(0, size[1], unit):
        for x in range(0, size[0], unit):
            color = (37, 36, 42, 255) if (x // unit + y // unit) % 2 == 0 else (82, 79, 89, 255)
            draw.rectangle((x, y, x + unit - 1, y + unit - 1), fill=color)
    return result


def build_review(actions: dict[str, list[Image.Image]]) -> None:
    scale = 3
    label_h = 34
    review_dir = OUTPUT / "review"
    review_dir.mkdir(parents=True, exist_ok=True)
    label_font = font(17)
    for action, frames in actions.items():
        cols = 4
        rows = (len(frames) + cols - 1) // cols
        tile_w = CELL[0] * scale
        tile_h = CELL[1] * scale + label_h
        sheet = Image.new("RGB", (cols * tile_w, rows * tile_h), (24, 23, 28))
        draw = ImageDraw.Draw(sheet)
        hashes = [sha256(frame) for frame in frames]
        for index, frame in enumerate(frames):
            x = index % cols * tile_w
            y = index // cols * tile_h
            duplicate = next((prior for prior in range(index) if hashes[prior] == hashes[index]), None)
            suffix = f" =f{duplicate:02d}" if duplicate is not None else " unique"
            bbox = frame.getchannel("A").getbbox()
            draw.text((x + 6, y + 6), f"{action} f{index:02d}{suffix} {bbox}", font=label_font, fill=(244, 242, 247))
            bg = checker(CELL)
            bg.alpha_composite(frame)
            rendered = bg.convert("RGB").resize((CELL[0] * scale, CELL[1] * scale), Image.Resampling.NEAREST)
            sheet.paste(rendered, (x, y + label_h))
        sheet.save(review_dir / f"{action}-review-v3.png", optimize=True)


def main() -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    master = Image.open(ASSET / "identity-master-v4" / "ziling-main-neutral-192x208-v4a.png").convert("RGBA")

    idle_sources = [fit_source_to_master(normalize_pose(pose), master) for pose in split_poses(SOURCE / "idle-source-alpha-v3.png", 3)]
    # Lock the whole v4a body. Only the eye band is transferred from the new
    # source, preventing any generated shoulder, hand, skirt or shoe drift.
    idle_eye_boxes = ((66, 55, 97, 70), (95, 55, 126, 70))
    idle_keyposes = [
        alpha_blend_patches(master, source, idle_eye_boxes, feather=1.0)
        for source in idle_sources
    ]
    idle = [master, idle_keyposes[0], master, idle_keyposes[1], idle_keyposes[1], master, idle_keyposes[2], master]
    idle_durations = [360, 260, 340, 110, 120, 360, 300, 480]

    master_box = master.getchannel("A").getbbox()
    if master_box is None:
        raise ValueError("empty identity master")
    veil_sources = [place_in_bbox(pose, master_box) for pose in split_poses(SOURCE / "veil-touch-source-alpha-v3.png", 3)]
    # Preserve each complete authored two-arm gesture. Forcing every pose into
    # the same runtime envelope removes scale drift without reintroducing the
    # master's two clasped hands. Restore the master head, then overlay only
    # the acting hand where it crosses the cheek/veil.
    veil_keyposes: list[Image.Image] = []
    for index, source in enumerate(veil_sources):
        locked = replace_top_region(source, master, (38, 154), solid_bottom=82, fade_bottom=106)
        if index < 2:
            motion_region = [(52, 122), (53, 89), (57, 66), (60, 50), (68, 42), (82, 49), (80, 70), (74, 87), (76, 118), (66, 126)]
        else:
            motion_region = [(52, 119), (56, 91), (66, 73), (91, 68), (105, 80), (95, 96), (75, 106), (67, 124)]
        locked = overlay_polygon(locked, source, motion_region)
        veil_keyposes.append(locked)
    # Raise from the chest, reach the cheek, hold at the veil, then retrace the
    # same path.  The old order jumped from cheek to chest and back to cheek.
    veil_touch = [
        master,
        veil_keyposes[2],
        veil_keyposes[0],
        veil_keyposes[1],
        veil_keyposes[1],
        veil_keyposes[0],
        veil_keyposes[2],
        master,
    ]
    veil_durations = [240, 140, 170, 320, 240, 170, 140, 300]

    quiet_sources = [
        fit_source_to_master(normalize_pose(pose), master)
        for pose in split_poses(SOURCE / "quiet-listen-micro-source-alpha-v3.png", 3)
    ]
    # Follow Nangong Wan's restrained listen motion: keep the complete v4a
    # silhouette byte-identical and transfer only the eye/upper-veil band.
    # This prevents a generated three-quarter head from reading as a new face.
    quiet_eye_boxes = ((66, 55, 97, 70), (95, 55, 126, 70))
    quiet_keyposes = [
        alpha_blend_patches(master, source, quiet_eye_boxes, feather=1.0)
        for source in quiet_sources
    ]
    quiet_listen = [
        master,
        quiet_keyposes[0],
        quiet_keyposes[0],
        quiet_keyposes[1],
        quiet_keyposes[1],
        quiet_keyposes[2],
        quiet_keyposes[0],
        master,
    ]
    quiet_durations = [260, 180, 260, 330, 240, 180, 160, 340]

    salute_sources = [place_in_bbox(pose, master_box) for pose in split_poses(SOURCE / "hand-salute-source-alpha-v3.png", 3)]
    # The three poses were authored together and already keep a coherent head.
    # Do not apply a rectangular head patch: it would cut through the side hair
    # and create a visible horizontal seam at runtime size.
    salute_keyposes = [
        replace_top_region(source, master, (38, 154), solid_bottom=82, fade_bottom=106)
        if index < 2
        else source.copy()
        for index, source in enumerate(salute_sources)
    ]
    hand_salute = [master, salute_keyposes[0], salute_keyposes[1], salute_keyposes[1], salute_keyposes[2], salute_keyposes[1], salute_keyposes[0], master]
    salute_durations = [220, 130, 170, 340, 260, 150, 130, 220]

    turn_keyposes = [normalize_pose(pose) for pose in split_poses(SOURCE / "turn-back-source-alpha-v3.png", 3)]
    # All three poses turn monotonically toward viewer-right. Playback then
    # reverses through the same poses, so no opposite-direction jump remains.
    turn_back = [master, turn_keyposes[0], turn_keyposes[1], turn_keyposes[2], turn_keyposes[2], turn_keyposes[2], turn_keyposes[1], turn_keyposes[0], turn_keyposes[0], master]
    turn_durations = [240, 140, 170, 190, 360, 220, 170, 180, 140, 260]

    # The four poses in each flight sheet were authored as one coherent batch.
    # Keep each complete pose: replacing a rectangular head area cuts through
    # wind-blown hair and produces a visible vertical seam on light desktops.
    move_right_keyposes = normalize_flying(split_flight_sheet(SOURCE / "move-right-source-alpha-v3.png", 4))
    move_left_keyposes = normalize_flying(split_flight_sheet(SOURCE / "move-left-source-alpha-v3.png", 4))
    move_right = [move_right_keyposes[index] for index in (0, 1, 2, 3, 3, 2, 1, 0)]
    move_left = [move_left_keyposes[index] for index in (0, 1, 2, 3, 3, 2, 1, 0)]
    movement_durations = [100] * 8

    actions = {
        "idle": idle,
        "moveRight": move_right,
        "moveLeft": move_left,
        "handSalute": hand_salute,
        "veilTouch": veil_touch,
        "quietListen": quiet_listen,
        "turnBack": turn_back,
    }
    durations = {
        "idle": idle_durations,
        "moveRight": movement_durations,
        "moveLeft": movement_durations,
        "handSalute": salute_durations,
        "veilTouch": veil_durations,
        "quietListen": quiet_durations,
        "turnBack": turn_durations,
    }
    materialize(actions)
    for name, frames in actions.items():
        save_animation(frames, durations[name], OUTPUT / "animations" / f"{name}-quality-gate-v3.webp")
    build_review(actions)

    records: dict[str, object] = {"cellSize": list(CELL), "actions": {}}
    all_hashes: set[str] = set()
    for name, frames in actions.items():
        frame_records = []
        first_seen: dict[str, int] = {}
        for index, frame in enumerate(frames):
            digest = sha256(frame)
            bbox = frame.getchannel("A").getbbox()
            frame_records.append(
                {
                    "frame": index,
                    "sha256": digest,
                    "duplicateOf": first_seen.get(digest),
                    "alphaBox": bbox,
                    "borderTouched": bool(
                        bbox
                        and (bbox[0] == 0 or bbox[1] == 0 or bbox[2] == CELL[0] or bbox[3] == CELL[1])
                    ),
                }
            )
            first_seen.setdefault(digest, index)
            all_hashes.add(digest)
        records["actions"][name] = {"frameCount": len(frames), "frames": frame_records}
    records["totalFrames"] = sum(len(frames) for frames in actions.values())
    records["uniquePixelFrames"] = len(all_hashes)
    (OUTPUT / "audit-v3.json").write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"totalFrames": records["totalFrames"], "uniquePixelFrames": len(all_hashes)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
