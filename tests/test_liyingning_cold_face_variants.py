from pathlib import Path

from PIL import Image, ImageChops


ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tools/assets/liyingning/transparent/liyingning-character-master-v2.png"
STEMS = (
    "liyingning-character-master-v3-a-cold-calm",
    "liyingning-character-master-v3-b-anime-cold",
    "liyingning-character-master-v3-c-conservative",
)
CHROMA = tuple(ROOT / "tools/assets/liyingning/chroma" / f"{stem}.png" for stem in STEMS)
TRANSPARENT = tuple(
    ROOT / "tools/assets/liyingning/transparent" / f"{stem}.png" for stem in STEMS
)


def load_rgba(path: Path) -> Image.Image:
    assert path.is_file(), path
    with Image.open(path) as source:
        return source.convert("RGBA")


def visible_bbox(image: Image.Image) -> tuple[int, int, int, int]:
    bbox = image.getchannel("A").point(lambda value: 255 if value >= 32 else 0).getbbox()
    assert bbox is not None
    return bbox


def normalized_lower_body_mask(image: Image.Image) -> Image.Image:
    bbox = visible_bbox(image)
    subject = image.getchannel("A").crop(bbox)
    body = subject.crop((0, round(subject.height * 0.34), subject.width, subject.height))
    return body.resize((256, 256), Image.Resampling.NEAREST).point(
        lambda value: 255 if value >= 32 else 0
    )


def mask_iou(left: Image.Image, right: Image.Image) -> float:
    intersection = ImageChops.multiply(left, right)
    union = ImageChops.lighter(left, right)
    intersection_count = sum(1 for value in intersection.get_flattened_data() if value)
    union_count = sum(1 for value in union.get_flattened_data() if value)
    assert union_count
    return intersection_count / union_count


def test_all_three_cold_face_variant_sources_exist():
    for path in (*CHROMA, *TRANSPARENT):
        assert path.is_file(), path


def test_cold_face_variants_have_clean_alpha_padding_and_no_magenta_spill():
    for path in TRANSPARENT:
        image = load_rgba(path)
        assert image.width >= 768 and image.height >= 768
        alpha = image.getchannel("A")
        bbox = visible_bbox(image)
        assert bbox[0] >= 8 and bbox[1] >= 8
        assert bbox[2] <= image.width - 8 and bbox[3] <= image.height - 8
        for corner in (
            (0, 0),
            (image.width - 1, 0),
            (0, image.height - 1),
            (image.width - 1, image.height - 1),
        ):
            assert alpha.getpixel(corner) == 0
        magenta = sum(
            1
            for red, green, blue, alpha_value in image.get_flattened_data()
            if alpha_value >= 32 and red >= 180 and blue >= 150 and green <= 70
        )
        assert magenta <= 12


def test_cold_face_variants_keep_baseline_body_proportions_and_silhouette():
    baseline = load_rgba(BASELINE)
    baseline_bbox = visible_bbox(baseline)
    baseline_ratio = (baseline_bbox[2] - baseline_bbox[0]) / (
        baseline_bbox[3] - baseline_bbox[1]
    )
    baseline_body = normalized_lower_body_mask(baseline)
    for path in TRANSPARENT:
        candidate = load_rgba(path)
        candidate_bbox = visible_bbox(candidate)
        candidate_ratio = (candidate_bbox[2] - candidate_bbox[0]) / (
            candidate_bbox[3] - candidate_bbox[1]
        )
        assert abs(candidate_ratio - baseline_ratio) <= 0.05
        assert mask_iou(baseline_body, normalized_lower_body_mask(candidate)) >= 0.90
