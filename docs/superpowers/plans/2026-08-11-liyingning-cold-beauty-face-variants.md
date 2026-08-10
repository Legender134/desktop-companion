# Li Yingning Cold-Beauty Face Variants Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Produce three isolated “cold but not fierce” Li Yingning face variants from the approved three-head-tall master, with identical body, hair, costume, pose, and framing, then present a deterministic comparison sheet without changing the formal pet atlas or installation.

**Architecture:** Treat the approved `v2` chroma master as the only edit target and the anime close frame as the identity reference. Run three independent built-in ImageGen edits—A, B, and C—rather than chaining variants, remove each magenta background locally, enforce alpha and body-silhouette invariants with Pillow tests, and render all three beside the unchanged baseline at face and `192 × 208` scale.

**Tech Stack:** Codex built-in ImageGen, Pillow, the system ImageGen `remove_chroma_key.py` helper, pytest, Markdown.

## Global Constraints

- The approved body source remains `tools/assets/liyingning/chroma/liyingning-character-master-v2.png`; do not overwrite either `v2` master during candidate generation.
- All A/B/C edits must start independently from the same `v2` source; never edit B from A or C from B.
- Lock the top and side hair silhouette, two braids, head width, body, hands, empty-handed front pose, asymmetric sleeves, armor, sash, skirt, boots, scabbard, palette, canvas placement, and magenta background.
- Eye corners remain softly rounded and level; no sharp upturn, frown, angry brow, smile, baby blush, dead eyes, or shrewd/snobbish expression.
- A lowers eye opening about `10%`, pupil size about `6%`, and highlight area about `35%`; body proportions do not change.
- B lowers eye opening about `12%`, pupil size about `8%`, and may lengthen only the lower jaw and visible neck about `4%`; body proportions do not change.
- C lowers eye opening about `7%` and highlight area about `25%`; only blush and mouth corners otherwise change.
- Each candidate uses a flat removable magenta background and becomes an RGBA PNG with no visible magenta spill.
- Do not modify `pet.json`, `spritesheet.webp`, `%APPDATA%`, installed resources, actions, or the accepted saber.

---

### Task 1: Freeze Exact Candidate Prompts and Reference Roles

**Files:**
- Create: `tools/assets/liyingning/PROMPT-character-master-v3-cold-face-variants.md`
- Reference: `tools/assets/liyingning/chroma/liyingning-character-master-v2.png`
- Reference: `C:/Users/23644/AppData/Local/Temp/codex-clipboard-84e3cd5b-b1db-449d-99b7-6f330590de33.png`
- Reference: `docs/superpowers/specs/2026-08-11-liyingning-character-master-redesign.md`

**Interfaces:**
- Consumes: the approved baseline master and anime close reference.
- Produces: one shared invariant prompt plus exact A/B/C deltas used verbatim for three independent built-in ImageGen calls.

- [ ] **Step 1: Inspect the baseline and anime reference at original detail**

Use `view_image` on both referenced PNG files. Confirm the baseline supplies the complete editable asset and the anime frame supplies the cold-beauty expression: restrained upper lids, modest highlights, neutral mouth, limited blush, and a longer-looking lower face without sharp eye corners.

- [ ] **Step 2: Write the exact prompt document**

Create `tools/assets/liyingning/PROMPT-character-master-v3-cold-face-variants.md` with:

```markdown
# Li Yingning Cold-Beauty Face Variant Prompts

## Shared prompt

Use case: precise-object-edit
Asset type: desktop-pet character master face study
Input images: Image 1 is the only edit target and authoritative body, hair, costume, pose, framing, and background source. Image 2 is only the authoritative anime expression and facial-character reference.
Primary request: Change only Li Yingning's facial expression and the explicitly allowed internal face proportions. Create a cold, reserved, beautiful young woman who feels emotionally distant but not angry, cunning, snobbish, or fierce.
Preserve exactly: Image 1's canvas size and placement; approximately three-head-tall proportions; top and side hair silhouette; center-parted wispy bangs; both thin chest braids; head width; ears; shoulders; neck base; body; empty hands; front pose; viewer-left gray-white wide sleeve; viewer-right teal armored sleeve and drape; chest armor; silver cords; gold sash; layered skirt; boots; viewer-right hip scabbard; every garment detail and color; flat magenta background.
Facial invariants: warm brown softly rounded almond eyes; level gentle outer corners; calm upper lids; natural flat brows; small low-saturation red lips; no smile and no frown.
Constraints: one complete full-body character; no crop; no sharp or upturned eye corners; no angry brow; no calculating side-eye; no baby blush; no dead eyes; no weapon in hand; no added ornament; no red forehead mark; no shadow; no effect; no text; no watermark. Do not elongate the torso, skirt, arms, or legs. Do not shrink the head or redesign clothing.
Scene/backdrop: retain one perfectly flat solid magenta chroma-key background with generous padding and no floor, gradient, texture, shadow, or reflection.

## Variant A — cold calm (recommended)

Apply the shared prompt. Lower the vertical eye opening by about 10 percent while keeping the outer corners rounded and level. Reduce each pupil by about 6 percent and reduce catchlight area by about 35 percent. Press the upper lids down subtly, make the brows slightly flatter and closer to the eyes, remove visible cheek blush, and make the mouth corners perfectly level. Do not alter the jaw, neck, head silhouette, body, or costume.

## Variant B — closer to the anime

Apply the shared prompt. Lower the vertical eye opening by about 12 percent while keeping the outer corners rounded and level. Reduce each pupil by about 8 percent and reduce catchlight area by about 40 percent. Press the upper lids down subtly, flatten the brows, remove cheek blush, and level the mouth corners. Lengthen only the lower jaw and visible neck by about 4 percent without changing head width, hair, shoulder position, garment position, or overall three-head-tall body proportions.

## Variant C — conservative

Apply the shared prompt. Lower the vertical eye opening by about 7 percent while keeping the outer corners rounded and level. Keep pupil size nearly unchanged and reduce catchlight area by about 25 percent. Remove visible cheek blush and make the mouth corners level. Preserve the jaw, neck, head silhouette, body, and costume exactly.
```

- [ ] **Step 3: Verify all three prompts repeat critical invariants**

Run:

```powershell
rg -n "Variant A|Variant B|Variant C|rounded and level|three-head-tall|Do not elongate|body|costume|magenta" tools/assets/liyingning/PROMPT-character-master-v3-cold-face-variants.md
```

Expected: the shared prompt and all three deltas are present; only B permits a `4 percent` lower-jaw and visible-neck adjustment.

- [ ] **Step 4: Commit the prompt document**

```powershell
git add -- tools/assets/liyingning/PROMPT-character-master-v3-cold-face-variants.md
git commit -m "docs: lock Li Yingning cold face variant prompts"
```

### Task 2: Add Candidate Asset and Body-Lock Tests First

**Files:**
- Create: `tests/test_liyingning_cold_face_variants.py`
- Expected later: `tools/assets/liyingning/chroma/liyingning-character-master-v3-a-cold-calm.png`
- Expected later: `tools/assets/liyingning/chroma/liyingning-character-master-v3-b-anime-cold.png`
- Expected later: `tools/assets/liyingning/chroma/liyingning-character-master-v3-c-conservative.png`
- Expected later: `tools/assets/liyingning/transparent/liyingning-character-master-v3-a-cold-calm.png`
- Expected later: `tools/assets/liyingning/transparent/liyingning-character-master-v3-b-anime-cold.png`
- Expected later: `tools/assets/liyingning/transparent/liyingning-character-master-v3-c-conservative.png`

**Interfaces:**
- Consumes: the unchanged transparent `v2` baseline and six versioned candidate paths.
- Produces: tests for existence, transparency, padding, spill, aspect ratio, and normalized lower-body silhouette IoU.

- [ ] **Step 1: Write the failing candidate contract**

Create `tests/test_liyingning_cold_face_variants.py`:

```python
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
TRANSPARENT = tuple(ROOT / "tools/assets/liyingning/transparent" / f"{stem}.png" for stem in STEMS)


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
    baseline_ratio = (baseline_bbox[2] - baseline_bbox[0]) / (baseline_bbox[3] - baseline_bbox[1])
    baseline_body = normalized_lower_body_mask(baseline)
    for path in TRANSPARENT:
        candidate = load_rgba(path)
        candidate_bbox = visible_bbox(candidate)
        candidate_ratio = (candidate_bbox[2] - candidate_bbox[0]) / (
            candidate_bbox[3] - candidate_bbox[1]
        )
        assert abs(candidate_ratio - baseline_ratio) <= 0.05
        assert mask_iou(baseline_body, normalized_lower_body_mask(candidate)) >= 0.90
```

- [ ] **Step 2: Run the candidate test and verify RED**

Run:

```powershell
$env:PYTHONPATH=(Resolve-Path 'src').Path
.venv\Scripts\python.exe -m pytest tests\test_liyingning_cold_face_variants.py -q
```

Expected: FAIL at `test_all_three_cold_face_variant_sources_exist` because no `v3` A/B/C assets exist.

- [ ] **Step 3: Commit the failing contract**

```powershell
git add -- tests/test_liyingning_cold_face_variants.py
git commit -m "test: define Li Yingning cold face variant contract"
```

### Task 3: Generate Three Independent Face Variants and Extract Alpha

**Files:**
- Create: `tools/assets/liyingning/chroma/liyingning-character-master-v3-a-cold-calm.png`
- Create: `tools/assets/liyingning/chroma/liyingning-character-master-v3-b-anime-cold.png`
- Create: `tools/assets/liyingning/chroma/liyingning-character-master-v3-c-conservative.png`
- Create: `tools/assets/liyingning/transparent/liyingning-character-master-v3-a-cold-calm.png`
- Create: `tools/assets/liyingning/transparent/liyingning-character-master-v3-b-anime-cold.png`
- Create: `tools/assets/liyingning/transparent/liyingning-character-master-v3-c-conservative.png`

**Interfaces:**
- Consumes: the prompt document, baseline chroma master, and anime expression reference.
- Produces: three versioned full-body candidates with transparent backgrounds; no candidate replaces `v2`.

- [ ] **Step 1: Generate variant A from the baseline**

Use built-in ImageGen with the shared prompt plus `Variant A — cold calm (recommended)`. Pass Image 1 as `tools/assets/liyingning/chroma/liyingning-character-master-v2.png` and Image 2 as `C:/Users/23644/AppData/Local/Temp/codex-clipboard-84e3cd5b-b1db-449d-99b7-6f330590de33.png`. Copy the selected output to `tools/assets/liyingning/chroma/liyingning-character-master-v3-a-cold-calm.png`.

- [ ] **Step 2: Generate variant B independently from the baseline**

Use built-in ImageGen with the same shared prompt plus `Variant B — closer to the anime`. Use the same two reference paths; do not reference A. Copy the output to `tools/assets/liyingning/chroma/liyingning-character-master-v3-b-anime-cold.png`.

- [ ] **Step 3: Generate variant C independently from the baseline**

Use built-in ImageGen with the same shared prompt plus `Variant C — conservative`. Use the same two reference paths; do not reference A or B. Copy the output to `tools/assets/liyingning/chroma/liyingning-character-master-v3-c-conservative.png`.

- [ ] **Step 4: Remove all three magenta backgrounds**

Run the installed helper separately for A, B, and C:

```powershell
$helper = 'C:\Users\23644\.codex\skills\.system\imagegen\scripts\remove_chroma_key.py'
$stems = @(
  'liyingning-character-master-v3-a-cold-calm',
  'liyingning-character-master-v3-b-anime-cold',
  'liyingning-character-master-v3-c-conservative'
)
foreach ($stem in $stems) {
  .venv\Scripts\python.exe $helper `
    --input "tools\assets\liyingning\chroma\$stem.png" `
    --out "tools\assets\liyingning\transparent\$stem.png" `
    --auto-key border `
    --soft-matte `
    --transparent-threshold 12 `
    --opaque-threshold 220 `
    --despill
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
```

If one candidate alone has a visible fringe, rerun only that candidate with `--edge-contract 1`; never modify another candidate to compensate.

- [ ] **Step 5: Run the candidate contract**

Run:

```powershell
$env:PYTHONPATH=(Resolve-Path 'src').Path
.venv\Scripts\python.exe -m pytest tests\test_liyingning_cold_face_variants.py -q
```

Expected: `3 passed`. If the body-lock test fails, reject and regenerate only the failing candidate from the `v2` baseline with stricter pixel-region invariants.

- [ ] **Step 6: Commit only mechanically valid variant assets**

```powershell
git add -- `
  tools/assets/liyingning/chroma/liyingning-character-master-v3-a-cold-calm.png `
  tools/assets/liyingning/chroma/liyingning-character-master-v3-b-anime-cold.png `
  tools/assets/liyingning/chroma/liyingning-character-master-v3-c-conservative.png `
  tools/assets/liyingning/transparent/liyingning-character-master-v3-a-cold-calm.png `
  tools/assets/liyingning/transparent/liyingning-character-master-v3-b-anime-cold.png `
  tools/assets/liyingning/transparent/liyingning-character-master-v3-c-conservative.png
git commit -m "art: add Li Yingning cold face variants"
```

### Task 4: Render a Baseline/A/B/C Comparison Sheet

**Files:**
- Create: `tests/test_build_liyingning_cold_face_variants_review.py`
- Create: `tools/build_liyingning_cold_face_variants_review.py`
- Create: `work/liyingning-preview/character-master-v3-cold-face-variants-review.jpg`

**Interfaces:**
- Consumes: transparent baseline and A/B/C candidates.
- Produces: a `1280 × 620` four-column comparison with equal-scale face crops and actual `192 × 208` full-body cells.

- [ ] **Step 1: Write the failing review-renderer test**

Create `tests/test_build_liyingning_cold_face_variants_review.py`:

```python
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
```

- [ ] **Step 2: Run the review test and verify RED**

Run:

```powershell
.venv\Scripts\python.exe -m pytest tests\test_build_liyingning_cold_face_variants_review.py -q
```

Expected: FAIL because `tools/build_liyingning_cold_face_variants_review.py` does not exist.

- [ ] **Step 3: Implement the deterministic comparison renderer**

Create `tools/build_liyingning_cold_face_variants_review.py`:

```python
from pathlib import Path

from PIL import Image, ImageDraw


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "work/liyingning-preview/character-master-v3-cold-face-variants-review.jpg"
SOURCES = (
    ("BASELINE", ROOT / "tools/assets/liyingning/transparent/liyingning-character-master-v2.png"),
    ("A  COLD CALM", ROOT / "tools/assets/liyingning/transparent/liyingning-character-master-v3-a-cold-calm.png"),
    ("B  ANIME COLD", ROOT / "tools/assets/liyingning/transparent/liyingning-character-master-v3-b-anime-cold.png"),
    ("C  CONSERVATIVE", ROOT / "tools/assets/liyingning/transparent/liyingning-character-master-v3-c-conservative.png"),
)
PANEL = (320, 620)
CELL = (192, 208)
FOOTLINE = 204


def alpha_bbox(image: Image.Image) -> tuple[int, int, int, int]:
    bbox = image.getchannel("A").point(lambda value: 255 if value >= 32 else 0).getbbox()
    if bbox is None:
        raise ValueError("character image is fully transparent")
    return bbox


def face_crop(image: Image.Image) -> Image.Image:
    bbox = alpha_bbox(image)
    center_x = (bbox[0] + bbox[2]) // 2
    face_width = round((bbox[2] - bbox[0]) * 0.60)
    bottom = bbox[1] + round((bbox[3] - bbox[1]) * 0.44)
    face = image.crop((center_x - face_width // 2, bbox[1], center_x + face_width // 2, bottom))
    face.thumbnail((286, 310), Image.Resampling.LANCZOS)
    return face


def fit_to_cell(image: Image.Image) -> Image.Image:
    subject = image.crop(alpha_bbox(image))
    scale = min(184 / subject.width, 198 / subject.height)
    subject = subject.resize(
        (round(subject.width * scale), round(subject.height * scale)),
        Image.Resampling.LANCZOS,
    )
    frame = Image.new("RGBA", CELL, (0, 0, 0, 0))
    frame.alpha_composite(subject, ((CELL[0] - subject.width) // 2, FOOTLINE - subject.height))
    return frame


def checker(size: tuple[int, int], tile: int = 16) -> Image.Image:
    image = Image.new("RGBA", size, (0, 0, 0, 255))
    draw = ImageDraw.Draw(image)
    colors = ((190, 196, 202, 255), (228, 232, 236, 255))
    for y in range(0, size[1], tile):
        for x in range(0, size[0], tile):
            draw.rectangle(
                (x, y, x + tile - 1, y + tile - 1),
                fill=colors[((x // tile) + (y // tile)) % 2],
            )
    return image


def main() -> None:
    canvas = Image.new("RGB", (PANEL[0] * len(SOURCES), PANEL[1]), (222, 226, 230))
    for column, (label, path) in enumerate(SOURCES):
        with Image.open(path) as source:
            image = source.convert("RGBA")
        panel = Image.new("RGBA", PANEL, (210, 216, 220, 255))
        face = face_crop(image)
        panel.alpha_composite(face, ((PANEL[0] - face.width) // 2, 42))
        full_background = checker((PANEL[0], 250))
        full = fit_to_cell(image)
        full_background.alpha_composite(full, ((PANEL[0] - CELL[0]) // 2, 26))
        panel.alpha_composite(full_background, (0, 370))
        ImageDraw.Draw(panel).text((12, 12), label, fill=(28, 32, 38, 255))
        canvas.paste(panel.convert("RGB"), (column * PANEL[0], 0))
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(OUTPUT, quality=95)


if __name__ == "__main__":
    main()
```

- [ ] **Step 4: Run both new test files and verify GREEN**

Run:

```powershell
$env:PYTHONPATH=(Resolve-Path 'src').Path
.venv\Scripts\python.exe -m pytest `
  tests\test_liyingning_cold_face_variants.py `
  tests\test_build_liyingning_cold_face_variants_review.py -q
```

Expected: `4 passed`.

- [ ] **Step 5: Render and inspect the comparison**

Run:

```powershell
.venv\Scripts\python.exe tools\build_liyingning_cold_face_variants_review.py
```

Inspect all four full images at original detail and the comparison sheet. Reject any variant with sharp eye corners, a snobbish or angry expression, dead eyes, retained baby blush, smile, face identity drift, or any change to hair, body, clothing, hands, scabbard, placement, or proportions.

- [ ] **Step 6: Commit the renderer and test**

```powershell
git add -- `
  tests/test_build_liyingning_cold_face_variants_review.py `
  tools/build_liyingning_cold_face_variants_review.py
git commit -m "tools: add Li Yingning cold face comparison review"
```

- [ ] **Step 7: Present A/B/C for user selection only**

Show `work/liyingning-preview/character-master-v3-cold-face-variants-review.jpg` and the three transparent candidate paths. Report built-in ImageGen mode, prompt path, `4 passed`, and any candidate rejected before presentation. Do not overwrite `v2`, update actions, rebuild the atlas, or install resources until the user chooses one face.
