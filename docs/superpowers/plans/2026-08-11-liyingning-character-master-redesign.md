# Li Yingning Character Master Redesign Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Produce one anime-faithful, front-facing, empty-handed Li Yingning character master and a `192 × 208` review sheet without modifying any action or installed pet resource.

**Architecture:** Use the locally captured anime full-body and close reference frames as identity sources for one built-in ImageGen generation on a flat magenta background. Preserve the accepted saber as a separate untouched asset, remove the chroma key locally, then run deterministic Pillow validation and review rendering before asking the user to accept or reject the character master.

**Tech Stack:** Codex built-in ImageGen, Pillow, the system ImageGen `remove_chroma_key.py` helper, pytest, Markdown.

## Global Constraints

- Retain only `tools/assets/liyingning/transparent/liyingning-weapon-reference-v7.png` from the existing Li Yingning art; do not edit or composite it into this master.
- Do not reuse the current Li Yingning face, body, idle, movement, salute, atlas, or installed sprites.
- Produce a front-facing, full-body, empty-handed, roughly three-head-tall refined 2D chibi character.
- Anime reference controls identity and clothing; Nangong Wan controls only the desktop-pet proportions, soft 2D rendering language, and review quality.
- Preserve the asymmetric outfit: character-right gray-white wide sleeve on viewer-left, character-left teal armored sleeve and shoulder on viewer-right.
- Keep the character-left hip scabbard on viewer-right, but add no handheld weapon, magic circle, glow, text, watermark, floor, or shadow.
- Generate on one perfectly flat `#ff00ff` background and remove it locally.
- Do not modify `pet.json`, `spritesheet.webp`, `%APPDATA%`, or the installed application until the user explicitly approves the master.

---

### Task 1: Freeze the Reference Set and Generation Prompt

**Files:**
- Create: `tools/assets/liyingning/PROMPT-character-master-v2.md`
- Reference: `work/liyingning-anime-reference-v2/frame-06.73s.png`
- Reference: `work/liyingning-anime-reference-v2/frame-07.51s.png`
- Reference: `C:/Users/23644/AppData/Local/Temp/codex-clipboard-61c6f1fa-607c-4752-8814-da45edf15fab.png`
- Reference: `src/shiyi_desktop_pet/resources/pets/nangongwan/spritesheet.webp`

**Interfaces:**
- Consumes: the approved design in `docs/superpowers/specs/2026-08-11-liyingning-character-master-redesign.md`.
- Produces: one exact prompt document used verbatim for built-in ImageGen; anime images are identity references and the Nangong Wan frame is style/scale reference only.

- [ ] **Step 1: Inspect every visual reference at original detail**

Use `view_image` on the three anime images and on a separately extracted Nangong Wan idle frame. Confirm that the anime references expose the face, front hair, braids, asymmetric sleeves, waist armor, gold hanging sash, layered skirt, boots, and hip scabbard.

- [ ] **Step 2: Write the exact generation prompt**

Create `tools/assets/liyingning/PROMPT-character-master-v2.md` with this content:

```markdown
Use case: stylized-concept
Asset type: desktop-pet character master
Primary request: Create one anime-faithful refined 2D chibi character master of Li Yingning from the supplied Battle Through the Mortal Cultivation anime preview references.
Input images: anime full-body and close frames are identity and costume references; the Nangong Wan desktop-pet frame is only a proportion, clean silhouette, and soft 2D finish reference.
Scene/backdrop: perfectly flat solid #ff00ff chroma-key background, one uniform color, no texture, no gradient, no floor plane.
Subject: one front-facing full-body young Chinese xianxia woman, about three heads tall, standing naturally with a stable vertical torso; empty hands lowered and slightly separated from the body so both sleeves and waist structures remain readable.
Identity: youthful but not baby-faced; warm brown almond eyes; restrained upper eyelids; natural brows; small low-saturation red lips; calm, reserved, slightly respectful expression. Long black hair gathered back at the crown, center-parted wispy bangs, temple locks, and two thin braids falling near the chest. No large crown and no red forehead mark.
Costume: gray-white crossed inner robe; viewer-left character-right arm has the wide gray-white patterned sleeve; viewer-right character-left arm has the teal armored sleeve and shoulder with attached teal outer drape; brown-black light chest armor; black waist guard with silver-gray cords; one low-saturation gold hanging sash; layered gray-white and teal-green long skirt with dark protective panels; dark short boots; the anime-visible scabbard stays at the character-left hip on viewer-right.
Style/medium: premium soft 2D cel-shaded desktop-pet illustration matching the clean large color blocks, restrained highlights, readable facial features, and polished silhouette quality of the supplied Nangong Wan reference; not a copy of Nangong Wan's face, hair, costume, mark, or pose.
Composition/framing: centered portrait canvas, complete body and boots visible, generous padding, no crop, no perspective distortion, no turn, no head tilt.
Lighting/mood: soft neutral studio-like cel lighting; calm and respectful.
Constraints: preserve left-right costume asymmetry exactly; normal hands and wrists; keep original width-to-height proportions; one character only; no handheld saber; no magic circle; no spell effect; no ground shadow; no reflection; no text; no watermark; do not reuse the rejected existing Li Yingning character design.
Avoid: generic fantasy crown, round baby face, huge sparkling eyes, symmetric sleeves, plastic 3D figurine rendering, photorealism, heavy texture noise, black crushed clothing, extra fingers, hidden hands, duplicated scabbards, magenta color inside the subject.
```

- [ ] **Step 3: Verify the prompt has no ambiguous handedness**

Run:

```powershell
rg -n "viewer-left|viewer-right|character-right|character-left|handheld saber|scabbard" tools/assets/liyingning/PROMPT-character-master-v2.md
```

Expected: all six constraints are present and the wide sleeve/scabbard sides do not conflict.

- [ ] **Step 4: Commit the prompt**

```powershell
git add -- tools/assets/liyingning/PROMPT-character-master-v2.md
git commit -m "docs: lock Li Yingning character master prompt"
```

### Task 2: Add Mechanical Validation Before Generating the Master

**Files:**
- Create: `tests/test_liyingning_character_master.py`
- Expected later: `tools/assets/liyingning/chroma/liyingning-character-master-v2.png`
- Expected later: `tools/assets/liyingning/transparent/liyingning-character-master-v2.png`

**Interfaces:**
- Consumes: versioned chroma and transparent candidate paths.
- Produces: a mechanical contract for alpha, padding, coverage, chroma spill, and minimum source resolution.

- [ ] **Step 1: Write the missing-asset and alpha tests**

Create `tests/test_liyingning_character_master.py`:

```python
from pathlib import Path

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
CHROMA = ROOT / "tools/assets/liyingning/chroma/liyingning-character-master-v2.png"
MASTER = ROOT / "tools/assets/liyingning/transparent/liyingning-character-master-v2.png"


def test_liyingning_character_master_sources_exist():
    assert CHROMA.is_file()
    assert MASTER.is_file()


def test_liyingning_character_master_has_clean_transparency_and_padding():
    with Image.open(MASTER) as source:
        image = source.convert("RGBA")
    assert image.width >= 768
    assert image.height >= 768
    alpha = image.getchannel("A")
    bbox = alpha.point(lambda value: 255 if value >= 32 else 0).getbbox()
    assert bbox is not None
    assert bbox[0] >= 8 and bbox[1] >= 8
    assert bbox[2] <= image.width - 8 and bbox[3] <= image.height - 8
    for corner in ((0, 0), (image.width - 1, 0), (0, image.height - 1), (image.width - 1, image.height - 1)):
        assert alpha.getpixel(corner) == 0
    visible = sum(1 for value in alpha.get_flattened_data() if value >= 32)
    coverage = visible / (image.width * image.height)
    assert 0.08 <= coverage <= 0.72


def test_liyingning_character_master_has_no_visible_magenta_spill():
    with Image.open(MASTER) as source:
        image = source.convert("RGBA")
    magenta_pixels = sum(
        1
        for red, green, blue, alpha in image.get_flattened_data()
        if alpha >= 32 and red >= 180 and blue >= 150 and green <= 70
    )
    assert magenta_pixels <= 12
```

- [ ] **Step 2: Run the tests and verify they fail because the candidate does not exist**

Run:

```powershell
$env:PYTHONPATH=(Resolve-Path 'src').Path
.venv\Scripts\python.exe -m pytest tests\test_liyingning_character_master.py -q
```

Expected: FAIL at `test_liyingning_character_master_sources_exist` because both `v2` assets are absent.

- [ ] **Step 3: Commit the failing contract**

```powershell
git add -- tests/test_liyingning_character_master.py
git commit -m "test: define Li Yingning master asset contract"
```

### Task 3: Generate, Extract, and Review the First Candidate

**Files:**
- Create: `tools/assets/liyingning/chroma/liyingning-character-master-v2.png`
- Create: `tools/assets/liyingning/transparent/liyingning-character-master-v2.png`
- Create: `tools/build_liyingning_character_master_review.py`
- Create: `work/liyingning-preview/character-master-v2-review.jpg`

**Interfaces:**
- Consumes: exact prompt from Task 1 and mechanical contract from Task 2.
- Produces: one versioned candidate master plus one review sheet; no formal pet resource changes.

- [ ] **Step 1: Generate one candidate with built-in ImageGen**

Use the exact Task 1 prompt and the inspected anime identity references. Generate a single portrait-oriented candidate. Do not include the accepted saber reference because this master is empty-handed.

- [ ] **Step 2: Copy the built-in output into the workspace**

Copy the selected generated PNG from `$CODEX_HOME/generated_images/...` to:

```text
tools/assets/liyingning/chroma/liyingning-character-master-v2.png
```

Do not overwrite any existing `v1` or action asset.

- [ ] **Step 3: Remove the flat magenta background**

Run:

```powershell
.venv\Scripts\python.exe "C:\Users\23644\.codex\skills\.system\imagegen\scripts\remove_chroma_key.py" `
  --input "tools\assets\liyingning\chroma\liyingning-character-master-v2.png" `
  --out "tools\assets\liyingning\transparent\liyingning-character-master-v2.png" `
  --auto-key border `
  --soft-matte `
  --transparent-threshold 12 `
  --opaque-threshold 220 `
  --despill
```

If a thin magenta edge remains, rerun once with `--edge-contract 1`; do not switch to CLI native transparency.

- [ ] **Step 4: Run the asset contract**

Run:

```powershell
$env:PYTHONPATH=(Resolve-Path 'src').Path
.venv\Scripts\python.exe -m pytest tests\test_liyingning_character_master.py -q
```

Expected: `3 passed`.

- [ ] **Step 5: Create the deterministic review renderer**

Create `tools/build_liyingning_character_master_review.py` with:

```python
from pathlib import Path

from PIL import Image, ImageDraw


ROOT = Path(__file__).resolve().parents[1]
MASTER = ROOT / "tools/assets/liyingning/transparent/liyingning-character-master-v2.png"
OUTPUT = ROOT / "work/liyingning-preview/character-master-v2-review.jpg"
CELL = (192, 208)
FOOTLINE = 204


def fit_to_cell(source: Image.Image) -> Image.Image:
    image = source.convert("RGBA")
    bbox = image.getchannel("A").point(lambda value: 255 if value >= 32 else 0).getbbox()
    if bbox is None:
        raise ValueError("character master is fully transparent")
    cropped = image.crop(bbox)
    scale = min(184 / cropped.width, 198 / cropped.height)
    resized = cropped.resize(
        (round(cropped.width * scale), round(cropped.height * scale)),
        Image.Resampling.LANCZOS,
    )
    frame = Image.new("RGBA", CELL, (0, 0, 0, 0))
    frame.alpha_composite(resized, ((CELL[0] - resized.width) // 2, FOOTLINE - resized.height))
    return frame


def main() -> None:
    with Image.open(MASTER) as source:
        full = source.convert("RGBA")
    frame = fit_to_cell(full)
    panel_size = (320, 300)
    canvas = Image.new("RGB", (panel_size[0] * 3, panel_size[1]), (235, 238, 241))
    backgrounds = ((210, 216, 220), (25, 31, 39))
    for column, background in enumerate(backgrounds):
        panel = Image.new("RGBA", panel_size, (*background, 255))
        panel.alpha_composite(frame, ((panel.width - frame.width) // 2, 54))
        ImageDraw.Draw(panel).text((12, 12), ("LIGHT", "DARK")[column], fill=(30, 35, 40, 255) if column == 0 else (240, 242, 245, 255))
        canvas.paste(panel.convert("RGB"), (column * panel_size[0], 0))
    alpha_bbox = full.getchannel("A").point(lambda value: 255 if value >= 32 else 0).getbbox()
    if alpha_bbox is None:
        raise ValueError("character master is fully transparent")
    face_bottom = alpha_bbox[1] + max(1, round((alpha_bbox[3] - alpha_bbox[1]) * 0.42))
    face = full.crop((alpha_bbox[0], alpha_bbox[1], alpha_bbox[2], face_bottom))
    face.thumbnail((280, 245), Image.Resampling.LANCZOS)
    face_panel = Image.new("RGBA", panel_size, (205, 212, 217, 255))
    face_panel.alpha_composite(face, ((panel_size[0] - face.width) // 2, 42))
    ImageDraw.Draw(face_panel).text((12, 12), "FACE / HAIR", fill=(30, 35, 40, 255))
    canvas.paste(face_panel.convert("RGB"), (panel_size[0] * 2, 0))
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(OUTPUT, quality=95)


if __name__ == "__main__":
    main()
```

- [ ] **Step 6: Render and inspect the review sheet**

Run:

```powershell
.venv\Scripts\python.exe tools\build_liyingning_character_master_review.py
```

Inspect `work/liyingning-preview/character-master-v2-review.jpg` and the transparent master at original detail. Reject the candidate before user review if the face, braids, sleeve asymmetry, hands, waist structures, skirt layering, boots, or scabbard do not match the approved specification.

- [ ] **Step 7: Present only the candidate for user approval**

Show the transparent master and review sheet. Report the built-in ImageGen mode, exact prompt path, chroma and transparent output paths, and mechanical test result. Do not modify the pet atlas or installation.
