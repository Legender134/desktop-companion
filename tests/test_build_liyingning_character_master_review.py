from pathlib import Path
import subprocess
import sys

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/build_liyingning_character_master_review.py"
REVIEW = ROOT / "work/liyingning-preview/character-master-v2-review.jpg"


def test_review_builder_renders_four_fixed_size_panels():
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    with Image.open(REVIEW) as image:
        assert image.size == (1280, 300)
