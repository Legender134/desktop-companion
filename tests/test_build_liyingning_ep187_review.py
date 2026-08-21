from pathlib import Path
import subprocess
import sys

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/build_liyingning_ep187_review.py"
OUTPUT = ROOT / "work/liyingning-ep187-preview/master-review-v1.jpg"
CORE_OUTPUT = ROOT / "work/liyingning-ep187-preview/core-keyposes-v1.jpg"
DRAW_OUTPUT = ROOT / "work/liyingning-ep187-preview/draw-saber-keyposes-v1.jpg"
FINAL_JPG = ROOT / "work/liyingning-ep187-preview/final-review-v1.jpg"
FINAL_WEBP = ROOT / "work/liyingning-ep187-preview/final-review-v1.webp"
CHROMA = (
    ROOT
    / "tools/assets/liyingning/rebuild-ep187-v1/chroma/liyingning-ep187-master-v1.png"
)
MASTER = (
    ROOT
    / "tools/assets/liyingning/rebuild-ep187-v1/transparent/liyingning-ep187-master-v1.png"
)


def test_ep187_master_has_clean_transparency_and_padding():
    assert CHROMA.is_file()
    assert MASTER.is_file()

    with Image.open(MASTER) as source:
        image = source.convert("RGBA")
    assert max(image.size) >= 1536
    alpha = image.getchannel("A")
    assert alpha.getextrema() == (0, 255)
    bbox = alpha.point(lambda value: 255 if value >= 32 else 0).getbbox()
    assert bbox is not None
    assert bbox[0] >= 8 and bbox[1] >= 8
    assert bbox[2] <= image.width - 8 and bbox[3] <= image.height - 8
    for corner in (
        (0, 0),
        (image.width - 1, 0),
        (0, image.height - 1),
        (image.width - 1, image.height - 1),
    ):
        assert alpha.getpixel(corner) == 0

    magenta_pixels = sum(
        1
        for red, green, blue, pixel_alpha in image.get_flattened_data()
        if pixel_alpha >= 32 and red >= 180 and blue >= 150 and green <= 70
    )
    assert magenta_pixels <= 12


def test_ep187_master_review_has_identity_and_scale_panels():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "master"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    with Image.open(OUTPUT) as image:
        assert image.size == (1600, 600)


def test_ep187_core_review_has_source_and_runtime_rows():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "core"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    with Image.open(CORE_OUTPUT) as image:
        assert image.size == (1400, 1920)


def test_ep187_draw_saber_review_has_source_and_runtime_rows():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "draw-saber"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    with Image.open(DRAW_OUTPUT) as image:
        assert image.size == (1680, 480)


def test_ep187_final_review_renders_the_published_five_action_pack():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "final"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    with Image.open(FINAL_JPG) as image:
        assert image.size == (1800, 1100)
    with Image.open(FINAL_WEBP) as image:
        assert image.size == (1800, 1100)
