from pathlib import Path
import subprocess
import sys

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/build_liyingning_cold_face_variants_review.py"
OUTPUT = ROOT / "work/liyingning-preview/character-master-v3-cold-face-variants-review.jpg"


def test_cold_face_review_builder_renders_four_equal_columns():
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    with Image.open(OUTPUT) as image:
        assert image.size == (1280, 620)
