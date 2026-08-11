# Li Yingning Resident-Saber Actions Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Rebuild Li Yingning’s four-action pet pack so every frame uses the same accepted v7 saber at one fixed final-cell length, with the character’s right hand holding it continuously and the salute changing naturally to a two-hand grip.

**Architecture:** Keep the approved B character and v7 saber as immutable identity assets. Generate weaponless character poses, normalize them into the final `192 × 208` cell first, then use one focused saber-rig module to composite the same saber at a fixed `168`-pixel endpoint length and restore hand/occlusion masks above it. Stop at a four-key-pose review gate before producing the remaining animation sources, atlas, bundled resource, runtime QA, and installed-resource update.

**Tech Stack:** Python 3.13 project virtual environment, Pillow, pytest, Codex built-in ImageGen, the system ImageGen chroma-removal helper, PySide6 runtime QA, pet-pack v3 JSON/WebP.

## Global Constraints

- Official character source: `tools/assets/liyingning/chroma/liyingning-character-master-v2.png` and its transparent sibling; this is the user-selected B face.
- Only saber source: `tools/assets/liyingning/transparent/liyingning-weapon-reference-v7.png`; required SHA256 is `61B2422A1CD76C9D5E36ADDB3F7388DAD3EB877A50E5830334FA52AD49C37CCF`.
- Final cell is always `192 × 208`; saber endpoint length is always `168` pixels and visible antialias endpoint tolerance is `±1` pixel.
- Grip anchor is always `22%` from the ring-handle top toward the blade tip.
- Character right hand is the normal grip; the salute may add the left hand but may never remove the right-hand primary grip.
- Every frame of `idle`, `moveRight`, `moveLeft`, and `saluteWithSaber` contains exactly one complete saber. Future actions inherit the same rule.
- `moveRight` and `moveLeft` use independent art; never add `mirrorOf`.
- Preserve the hip scabbard; the resident saber never enters or replaces it.
- Do not alter the v7 saber pixels, B face, hair, asymmetric costume, palette, or accepted low-flight movement concept.
- Do not rebuild the formal atlas, modify `%APPDATA%`, or touch installed resources before the four static key poses pass user review.
- Use `.venv\Scripts\python.exe` for all project Python and pytest commands.

---

### Task 1: Build the Fixed-Length Saber Rig with Tests First

**Files:**
- Create: `tools/liyingning_saber_rig.py`
- Create: `tests/test_liyingning_saber_rig.py`

**Interfaces:**
- Consumes: the transparent v7 saber and final-cell RGBA body frames.
- Produces: `GripMask`, `SaberPlacement`, `SaberRender`, `load_weapon()`, `placement_endpoints()`, `render_saber()`, and `compose_with_saber()` for later review and atlas builders.

- [ ] **Step 1: Write the failing rig contract**

Create `tests/test_liyingning_saber_rig.py`:

```python
from hashlib import sha256
from math import dist

import pytest
from PIL import Image

from tools import liyingning_saber_rig as rig


def test_v7_saber_source_is_the_user_selected_asset():
    assert rig.WEAPON_PATH.is_file()
    assert sha256(rig.WEAPON_PATH.read_bytes()).hexdigest().upper() == rig.WEAPON_SHA256
    with Image.open(rig.WEAPON_PATH) as source:
        weapon = source.convert("RGBA")
    assert rig.alpha_bbox(weapon) == (303, 41, 476, 1972)


@pytest.mark.parametrize(
    "placement",
    (
        rig.SaberPlacement((76, 80), -23.0, (rig.GripMask((76, 80), (7, 8)),)),
        rig.SaberPlacement((70, 80), -25.0, (rig.GripMask((70, 80), (7, 8)),)),
        rig.SaberPlacement((122, 80), 25.0, (rig.GripMask((122, 80), (7, 8)),)),
        rig.SaberPlacement(
            (96, 70),
            -10.0,
            (
                rig.GripMask((91, 70), (7, 8)),
                rig.GripMask((102, 70), (7, 8)),
            ),
        ),
    ),
)
def test_rendered_saber_has_one_fixed_length_and_two_pixel_padding(placement):
    render = rig.render_saber(placement)
    assert dist(render.pommel, render.tip) == pytest.approx(168.0)
    bbox = rig.alpha_bbox(render.layer)
    assert bbox[0] >= 2 and bbox[1] >= 2
    assert bbox[2] <= 190 and bbox[3] <= 206
    grip_patch = render.layer.getchannel("A").crop(
        (placement.grip[0] - 7, placement.grip[1] - 8,
         placement.grip[0] + 8, placement.grip[1] + 9)
    )
    assert grip_patch.getbbox() is not None


def test_composition_restores_the_hand_above_the_handle():
    body = Image.new("RGBA", rig.CANVAS_SIZE, (0, 0, 0, 0))
    body.putpixel((76, 80), (240, 190, 160, 255))
    placement = rig.SaberPlacement(
        (76, 80), -23.0, (rig.GripMask((76, 80), (7, 8)),)
    )
    composed = rig.compose_with_saber(body, placement)
    assert composed.getpixel((76, 80)) == (240, 190, 160, 255)
```

- [ ] **Step 2: Run the rig test and verify RED**

Run:

```powershell
& .\.venv\Scripts\python.exe -m pytest tests\test_liyingning_saber_rig.py -q
```

Expected: collection fails because `tools.liyingning_saber_rig` does not exist.

- [ ] **Step 3: Implement the minimal saber rig**

Create `tools/liyingning_saber_rig.py` with these public definitions and behavior:

```python
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from math import cos, radians, sin
from pathlib import Path

from PIL import Image, ImageDraw


ROOT = Path(__file__).resolve().parents[1]
WEAPON_PATH = ROOT / "tools/assets/liyingning/transparent/liyingning-weapon-reference-v7.png"
WEAPON_SHA256 = "61B2422A1CD76C9D5E36ADDB3F7388DAD3EB877A50E5830334FA52AD49C37CCF"
CANVAS_SIZE = (192, 208)
SABER_LENGTH = 168
GRIP_RATIO = 0.22
EDGE_PADDING = 2


@dataclass(frozen=True)
class GripMask:
    center: tuple[int, int]
    radius: tuple[int, int]


@dataclass(frozen=True)
class SaberPlacement:
    grip: tuple[int, int]
    angle_deg: float
    hand_masks: tuple[GripMask, ...]


@dataclass(frozen=True)
class SaberRender:
    layer: Image.Image
    pommel: tuple[float, float]
    tip: tuple[float, float]


def alpha_bbox(image: Image.Image) -> tuple[int, int, int, int]:
    bbox = image.getchannel("A").point(lambda value: 255 if value >= 32 else 0).getbbox()
    if bbox is None:
        raise ValueError("image is fully transparent")
    return bbox


def load_weapon() -> Image.Image:
    actual = sha256(WEAPON_PATH.read_bytes()).hexdigest().upper()
    if actual != WEAPON_SHA256:
        raise ValueError(f"unexpected Li Yingning saber hash: {actual}")
    with Image.open(WEAPON_PATH) as source:
        weapon = source.convert("RGBA")
    return weapon.crop(alpha_bbox(weapon))


def placement_endpoints(placement: SaberPlacement) -> tuple[tuple[float, float], tuple[float, float]]:
    angle = radians(placement.angle_deg)
    direction = (sin(angle) * SABER_LENGTH, cos(angle) * SABER_LENGTH)
    pommel = (
        placement.grip[0] - direction[0] * GRIP_RATIO,
        placement.grip[1] - direction[1] * GRIP_RATIO,
    )
    tip = (pommel[0] + direction[0], pommel[1] + direction[1])
    return pommel, tip


def _weapon_stamp(weapon: Image.Image, angle_deg: float) -> Image.Image:
    width = max(1, round(weapon.width * SABER_LENGTH / weapon.height))
    scaled = weapon.resize((width, SABER_LENGTH), Image.Resampling.LANCZOS)
    side = (SABER_LENGTH + width) * 2
    center = side // 2
    stamp = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    stamp.alpha_composite(
        scaled,
        (round(center - width / 2), round(center - SABER_LENGTH * GRIP_RATIO)),
    )
    return stamp.rotate(
        angle_deg,
        resample=Image.Resampling.BICUBIC,
        center=(center, center),
        expand=False,
    )


def render_saber(placement: SaberPlacement) -> SaberRender:
    stamp = _weapon_stamp(load_weapon(), placement.angle_deg)
    pommel, tip = placement_endpoints(placement)
    for name, point in (("pommel", pommel), ("tip", tip)):
        if not (EDGE_PADDING <= point[0] <= CANVAS_SIZE[0] - EDGE_PADDING):
            raise ValueError(f"{name} crosses horizontal padding: {point}")
        if not (EDGE_PADDING <= point[1] <= CANVAS_SIZE[1] - EDGE_PADDING):
            raise ValueError(f"{name} crosses vertical padding: {point}")
    layer = Image.new("RGBA", CANVAS_SIZE, (0, 0, 0, 0))
    layer.alpha_composite(
        stamp,
        (round(placement.grip[0] - stamp.width / 2), round(placement.grip[1] - stamp.height / 2)),
    )
    bbox = alpha_bbox(layer)
    if bbox[0] < EDGE_PADDING or bbox[1] < EDGE_PADDING:
        raise ValueError(f"saber crosses top/left padding: {bbox}")
    if bbox[2] > CANVAS_SIZE[0] - EDGE_PADDING or bbox[3] > CANVAS_SIZE[1] - EDGE_PADDING:
        raise ValueError(f"saber crosses bottom/right padding: {bbox}")
    return SaberRender(layer, pommel, tip)


def _grip_mask(placement: SaberPlacement) -> Image.Image:
    mask = Image.new("L", CANVAS_SIZE, 0)
    draw = ImageDraw.Draw(mask)
    for grip_mask in placement.hand_masks:
        cx, cy = grip_mask.center
        rx, ry = grip_mask.radius
        draw.ellipse((cx - rx, cy - ry, cx + rx, cy + ry), fill=255)
    return mask


def compose_with_saber(body: Image.Image, placement: SaberPlacement) -> Image.Image:
    if body.size != CANVAS_SIZE:
        raise ValueError(f"expected {CANVAS_SIZE} body frame, got {body.size}")
    result = body.convert("RGBA").copy()
    result.alpha_composite(render_saber(placement).layer)
    return Image.composite(body.convert("RGBA"), result, _grip_mask(placement))
```

- [ ] **Step 4: Run the rig test and verify GREEN**

Run the Task 1 pytest command again. Expected: `6 passed`.

- [ ] **Step 5: Commit the isolated rig**

```powershell
git add -- tools/liyingning_saber_rig.py tests/test_liyingning_saber_rig.py
git commit -m "feat: add fixed Li Yingning saber rig"
```

### Task 2: Freeze the Four Weaponless Key-Pose Contract and ImageGen Prompts

**Files:**
- Create: `tools/assets/liyingning/PROMPT-resident-saber-actions-v9.md`
- Create: `tests/test_liyingning_resident_saber_keyposes.py`
- Create in Task 3: `tools/assets/liyingning/chroma/liyingning-resident-saber-idle-body-v9.png`
- Create in Task 3: `tools/assets/liyingning/chroma/liyingning-resident-saber-glide-right-body-v9.png`
- Create in Task 3: `tools/assets/liyingning/chroma/liyingning-resident-saber-glide-left-body-v9.png`
- Create in Task 3: `tools/assets/liyingning/chroma/liyingning-resident-saber-salute-hold-body-v9.png`
- Create in Task 3: `tools/assets/liyingning/transparent/liyingning-resident-saber-idle-body-v9.png`
- Create in Task 3: `tools/assets/liyingning/transparent/liyingning-resident-saber-glide-right-body-v9.png`
- Create in Task 3: `tools/assets/liyingning/transparent/liyingning-resident-saber-glide-left-body-v9.png`
- Create in Task 3: `tools/assets/liyingning/transparent/liyingning-resident-saber-salute-hold-body-v9.png`

**Interfaces:**
- Consumes: the approved B master, official preview frames, and accepted existing low-flight direction.
- Produces: four weaponless pose images whose hands are already shaped around the future fixed grip points.

- [ ] **Step 1: Write the exact shared prompt and pose deltas**

Create `tools/assets/liyingning/PROMPT-resident-saber-actions-v9.md`. The shared prompt must say:

```text
Use case: precise character-pose edit for a desktop-pet animation source.
Image 1 is the only identity, face, hair, costume, palette, scabbard, and chibi-proportion authority. Other images are pose or anime-action references only.
Preserve the selected B face, softly cold brown eyes, center-parted bangs, two thin braids, black hair silhouette, viewer-left gray-white wide sleeve, viewer-right teal armored sleeve, chest armor, silver cords, gold sash, layered skirt, boots, and hip scabbard.
Create one complete uncropped character on a perfectly flat solid magenta background. The character must be weaponless, but the character-right hand must form a natural closed grip around an invisible narrow handle at the requested pose location. Do not draw any sword, knife, rod, staff, sheath replacement, light trail, floor, shadow, text, or watermark. Do not alter the face or simplify clothing.
```

Append these exact pose deltas:

```text
IDLE: front-facing calm armed-ready stance; raise character-right forearm naturally so the closed grip sits between chest and waist; keep character-left arm relaxed; eyes open; full body and feet visible.
GLIDE RIGHT: preserve the accepted low forward artifact-flight posture toward screen right; hair and teal drape stream backward; character-right hand trails behind and below the torso in a closed grip; retain one compact cyan artifact ring directly beneath the feet as the only allowed effect; no walking or limping leg pose.
GLIDE LEFT: independently draw the same low forward artifact-flight posture toward screen left; preserve anatomical right-hand grip and asymmetric clothing; retain one compact cyan artifact ring directly beneath the feet as the only allowed effect; do not horizontally mirror the right-facing art.
SALUTE HOLD: front-facing anime-faithful bowed greeting; both hands meet at the center-left of the chest around one invisible narrow handle, character-right hand remains the primary lower grip; head lowered modestly; full body visible.
```

Append these exact animation-sheet deltas to the same prompt file:

```text
IDLE SHEET: make a 2-column by 1-row weaponless pose sheet on flat magenta. Cell 1 is the approved open-eye armed-ready body. Cell 2 is identical except for a natural blink. The right hand, body position, clothing, and invisible grip do not move.
GLIDE RIGHT SHEET: make a 2-column by 2-row weaponless pose sheet in row-major order: start, surge, high, settle. All four cells preserve the approved screen-right low-flight identity, compact cyan ring, anatomical right-hand invisible grip, and asymmetric costume. Change only natural body lift, hair, drape, and sleeve inertia.
GLIDE LEFT SHEET: make an independent 2-column by 2-row weaponless pose sheet in row-major order: start, surge, high, settle. All four cells preserve the approved screen-left low-flight identity, compact cyan ring, anatomical right-hand invisible grip, and asymmetric costume. Never mirror the right-facing sheet.
SALUTE SHEET: make a 2-column by 2-row weaponless pose sheet in row-major order: approach/open, hands close, two-hand hold, release. Preserve the approved B face and anime greeting. The close and hold cells wrap both hands around one invisible handle; the right hand remains the primary grip. Draw no saber, rod, or substitute prop.
```

- [ ] **Step 2: Write the failing asset contract**

Create `tests/test_liyingning_resident_saber_keyposes.py`:

```python
from pathlib import Path

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
STEMS = (
    "liyingning-resident-saber-idle-body-v9",
    "liyingning-resident-saber-glide-right-body-v9",
    "liyingning-resident-saber-glide-left-body-v9",
    "liyingning-resident-saber-salute-hold-body-v9",
)
CHROMA = tuple(ROOT / "tools/assets/liyingning/chroma" / f"{stem}.png" for stem in STEMS)
TRANSPARENT = tuple(ROOT / "tools/assets/liyingning/transparent" / f"{stem}.png" for stem in STEMS)


def test_all_four_resident_saber_body_keyposes_exist():
    for path in (*CHROMA, *TRANSPARENT):
        assert path.is_file(), path


def test_transparent_body_keyposes_have_padding_and_no_magenta():
    for path in TRANSPARENT:
        with Image.open(path) as source:
            image = source.convert("RGBA")
        assert image.width >= 768 and image.height >= 768
        alpha = image.getchannel("A")
        bbox = alpha.point(lambda value: 255 if value >= 32 else 0).getbbox()
        assert bbox is not None
        assert bbox[0] >= 8 and bbox[1] >= 8
        assert bbox[2] <= image.width - 8 and bbox[3] <= image.height - 8
        for corner in ((0, 0), (image.width - 1, 0), (0, image.height - 1), (image.width - 1, image.height - 1)):
            assert alpha.getpixel(corner) == 0
        magenta = sum(
            1
            for red, green, blue, alpha_value in image.get_flattened_data()
            if alpha_value >= 32 and red >= 180 and blue >= 150 and green <= 70
        )
        assert magenta <= 12
```

- [ ] **Step 3: Run the asset test and verify RED**

```powershell
& .\.venv\Scripts\python.exe -m pytest tests\test_liyingning_resident_saber_keyposes.py -q
```

Expected: FAIL because the eight v9 source files do not exist.

- [ ] **Step 4: Commit the prompt and failing contract**

```powershell
git add -- tools/assets/liyingning/PROMPT-resident-saber-actions-v9.md tests/test_liyingning_resident_saber_keyposes.py
git commit -m "test: define Li Yingning resident saber keyposes"
```

### Task 3: Generate and Extract the Four Weaponless Key Poses

**Files:**
- Create: the eight v9 key-pose files named in Task 2.
- Reference: `tools/assets/liyingning/chroma/liyingning-character-master-v2.png`
- Reference: `private-reference/liyingning/official-preview-v2/05.56-salute-hold.png`
- Reference: `private-reference/liyingning/official-preview-v2/06.09-salute-hold.png`
- Reference: `tools/assets/liyingning/chroma/liyingning-glide-right-weaponless-v8.png`
- Reference: `tools/assets/liyingning/chroma/liyingning-glide-left-weaponless-v8.png`

**Interfaces:**
- Consumes: exact Task 2 prompts and references.
- Produces: one weaponless full-body source for each approved key-pose role.

- [ ] **Step 1: Inspect every reference at original detail**

Use `view_image` on the B master, both official salute frames, and the two v8 weaponless flight sheets. Reject any pose reference that carries an old face into the identity role; only Image 1 may define the new face and costume.

- [ ] **Step 2: Generate each pose independently from the B master**

Use built-in ImageGen four times. Every call starts from the B chroma master and uses the shared prompt plus exactly one Task 2 pose delta. The flight calls may include the corresponding v8 weaponless flight sheet only as a pose reference. The salute call includes both official salute frames. Never reference one newly generated v9 pose from another v9 pose.

Copy the selected outputs to the four Task 2 chroma paths. Self-reject any output with a weapon, rod, empty open palm, wrong hand, changed face, mirrored asymmetric clothing, cropped hair/feet, or walking posture.

- [ ] **Step 3: Remove magenta backgrounds with the system helper**

```powershell
$helper='C:\Users\23644\.codex\skills\.system\imagegen\scripts\remove_chroma_key.py'
$stems=@(
  'liyingning-resident-saber-idle-body-v9',
  'liyingning-resident-saber-glide-right-body-v9',
  'liyingning-resident-saber-glide-left-body-v9',
  'liyingning-resident-saber-salute-hold-body-v9'
)
foreach($stem in $stems){
  & .\.venv\Scripts\python.exe $helper `
    --input "tools\assets\liyingning\chroma\$stem.png" `
    --out "tools\assets\liyingning\transparent\$stem.png" `
    --auto-key border --soft-matte `
    --transparent-threshold 12 --opaque-threshold 220 --despill --force
  if($LASTEXITCODE -ne 0){ exit $LASTEXITCODE }
}
```

- [ ] **Step 4: Run the asset contract and visually inspect transparent edges**

Run the Task 2 pytest command. Expected: `2 passed`. Inspect all four transparent images at original detail.

- [ ] **Step 5: Commit only mechanically valid key-pose bodies**

```powershell
git add -- tools/assets/liyingning/chroma/liyingning-resident-saber-*-body-v9.png tools/assets/liyingning/transparent/liyingning-resident-saber-*-body-v9.png
git commit -m "art: add Li Yingning resident saber body keyposes"
```

### Task 4: Compose the Four Fixed-Saber Key Poses and Stop for User Review

**Files:**
- Create: `tools/build_liyingning_resident_saber_review.py`
- Create: `tests/test_build_liyingning_resident_saber_review.py`
- Create: `work/liyingning-preview/resident-saber-keyposes-v9-review.jpg`
- Create: `work/liyingning-preview/resident-saber-keyposes-v9/*.png`

**Interfaces:**
- Consumes: Task 1 rig and Task 3 weaponless bodies.
- Produces: four final-cell RGBA key poses and a `1280 × 620` equal-column review sheet.

- [ ] **Step 1: Write the failing review-builder test**

```python
from pathlib import Path
import subprocess
import sys

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/build_liyingning_resident_saber_review.py"
REVIEW = ROOT / "work/liyingning-preview/resident-saber-keyposes-v9-review.jpg"
NAMES = ("idle", "glide-right", "glide-left", "salute-hold")


def test_resident_saber_review_builder_outputs_four_fixed_cells():
    result = subprocess.run([sys.executable, str(SCRIPT)], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    with Image.open(REVIEW) as review:
        assert review.size == (1280, 620)
    for name in NAMES:
        with Image.open(ROOT / "work/liyingning-preview/resident-saber-keyposes-v9" / f"{name}.png") as frame:
            assert frame.size == (192, 208)
            assert frame.mode == "RGBA"
```

- [ ] **Step 2: Run the review test and verify RED**

Expected: FAIL because the review builder does not exist.

- [ ] **Step 3: Implement the review builder with these exact canonical placements**

The script must normalize each body without stretching, place feet at row `204`, then call `compose_with_saber()` using:

```python
KEY_POSES = {
    "idle": ("liyingning-resident-saber-idle-body-v9.png", 198, 0, 0,
             SaberPlacement((76, 80), -23.0, (GripMask((76, 80), (7, 8)),))),
    "glide-right": ("liyingning-resident-saber-glide-right-body-v9.png", 194, 0, 0,
                    SaberPlacement((70, 80), -25.0, (GripMask((70, 80), (7, 8)),))),
    "glide-left": ("liyingning-resident-saber-glide-left-body-v9.png", 194, 0, 0,
                   SaberPlacement((122, 80), 25.0, (GripMask((122, 80), (7, 8)),))),
    "salute-hold": ("liyingning-resident-saber-salute-hold-body-v9.png", 198, 0, 0,
                     SaberPlacement((96, 70), -10.0,
                       (GripMask((91, 70), (7, 8)), GripMask((102, 70), (7, 8))))),
}
```

If a generated hand does not land on its required grip point after normalization, reject and regenerate that one body pose. Do not move the fixed grip point outside the approved table and do not shorten the saber to meet the hand.

Render each column with a large face/hand/saber crop above and the actual `192 × 208` frame on checkerboard below. Save the four RGBA final cells separately for later animation references.

- [ ] **Step 4: Run Task 1, Task 2, and review-builder tests**

```powershell
& .\.venv\Scripts\python.exe -m pytest `
  tests\test_liyingning_saber_rig.py `
  tests\test_liyingning_resident_saber_keyposes.py `
  tests\test_build_liyingning_resident_saber_review.py -q
```

Expected: all tests pass.

- [ ] **Step 5: Inspect the four cells and review sheet at original detail**

Reject any cell with an open or misplaced grip, wrong hand, floating handle, hand behind the handle, clipped tip, changed v7 silhouette, changed B face, or stiff walking pose.

- [ ] **Step 6: Commit the deterministic review tool and test**

```powershell
git add -- tools/build_liyingning_resident_saber_review.py tests/test_build_liyingning_resident_saber_review.py
git commit -m "tools: add Li Yingning resident saber review"
```

- [ ] **Step 7: USER REVIEW CHECKPOINT**

Show `work/liyingning-preview/resident-saber-keyposes-v9-review.jpg`. Stop and wait for explicit approval of all four poses. If one pose is rejected, regenerate only that body from the B master and repeat Task 3 Steps 3–4 plus Task 4 Steps 4–5. Do not proceed to animation sheets before approval.

### Task 5: Generate the Four Weaponless Animation Source Sheets

**Files:**
- Create: `tools/assets/liyingning/chroma/liyingning-resident-saber-idle-sheet-v9.png` (`2 × 1`)
- Create: `tools/assets/liyingning/chroma/liyingning-resident-saber-glide-right-sheet-v9.png` (`2 × 2`)
- Create: `tools/assets/liyingning/chroma/liyingning-resident-saber-glide-left-sheet-v9.png` (`2 × 2`)
- Create: `tools/assets/liyingning/chroma/liyingning-resident-saber-salute-sheet-v9.png` (`2 × 2`)
- Create: matching transparent files.
- Modify: `tests/test_liyingning_resident_saber_keyposes.py`

**Interfaces:**
- Consumes: user-approved Task 4 cells as pose anchors.
- Produces: 14 weaponless source poses used to construct 34 final action frames.

- [ ] **Step 1: Extend the asset test and verify RED**

Add literal expected paths and grid shapes to the Task 2 test:

```python
SHEETS = {
    "liyingning-resident-saber-idle-sheet-v9": (2, 1),
    "liyingning-resident-saber-glide-right-sheet-v9": (2, 2),
    "liyingning-resident-saber-glide-left-sheet-v9": (2, 2),
    "liyingning-resident-saber-salute-sheet-v9": (2, 2),
}


def test_animation_source_sheets_have_exact_grids():
    for stem, (columns, rows) in SHEETS.items():
        for folder in ("chroma", "transparent"):
            path = ROOT / "tools/assets/liyingning" / folder / f"{stem}.png"
            assert path.is_file(), path
            with Image.open(path) as source:
                assert source.width % columns == 0
                assert source.height % rows == 0
```

Run the test. Expected: FAIL because the eight sheet files do not exist.

- [ ] **Step 2: Generate the idle sheet independently**

Reference the approved idle cell and B master. Generate a `2 × 1` weaponless magenta sheet: open-eye armed-ready body and identical blink body. Both right hands stay at the same invisible grip. No saber or prop.

- [ ] **Step 3: Generate each direction sheet independently**

Reference only the corresponding approved flight cell and B master. Each `2 × 2` sheet contains start, surge, high, and settle body poses. Hair, teal drape, sleeves, torso lean, and legs change naturally; the anatomical right-hand invisible grip remains compatible with that direction’s placement table. Never mirror one direction to create the other.

- [ ] **Step 4: Generate the salute sheet independently**

Reference the approved salute hold cell, B master, and official `05.56`, `06.09`, `06.58`, and `07.05` preview frames. Generate a `2 × 2` weaponless sheet in row-major order: approach/open, hands close, two-hand hold, release. The hold and close poses use two hands around one invisible grip. No saber or rod.

- [ ] **Step 5: Remove chroma, run the extended asset test, and inspect**

Use the same helper flags from Task 3 for all four sheets. Expected: the extended asset test passes. Inspect every one of the 14 cells and reject changed faces, open grips, duplicated fingers, mirrored clothing, or a walking/limping flight body.

- [ ] **Step 6: Commit the approved animation source sheets**

```powershell
git add -- tests/test_liyingning_resident_saber_keyposes.py tools/assets/liyingning/chroma/liyingning-resident-saber-*-sheet-v9.png tools/assets/liyingning/transparent/liyingning-resident-saber-*-sheet-v9.png
git commit -m "art: add Li Yingning resident saber animation sources"
```

### Task 6: Compose All 34 Saber Frames and Rebuild the Preview Pack

**Files:**
- Modify: `tools/liyingning_saber_rig.py`
- Modify: `tools/build_liyingning_pet.py`
- Create: `tests/test_liyingning_resident_saber_actions.py`
- Modify: `tests/test_liyingning_pet.py`
- Create: `tmp/liyingning-resident-saber-pack/pet.json`
- Create: `tmp/liyingning-resident-saber-pack/spritesheet.webp`
- Create: refreshed previews under `work/liyingning-preview/`

**Interfaces:**
- Consumes: the v9 weaponless sheets and Task 1 rig.
- Produces: `ACTION_PLACEMENTS`, 34 composed frames, a temporary v3 pack, contact sheet, GIFs, scale check, and metrics.

- [ ] **Step 1: Write the failing 34-frame placement contract**

Create `tests/test_liyingning_resident_saber_actions.py`:

```python
from math import dist

import pytest

from tools import liyingning_saber_rig as rig


def test_every_action_frame_has_one_fixed_saber_placement():
    assert {name: len(items) for name, items in rig.ACTION_PLACEMENTS.items()} == {
        "idle": 8,
        "moveRight": 8,
        "moveLeft": 8,
        "saluteWithSaber": 10,
    }
    for placements in rig.ACTION_PLACEMENTS.values():
        for placement in placements:
            pommel, tip = rig.placement_endpoints(placement)
            assert dist(pommel, tip) == pytest.approx(168.0)
            rig.render_saber(placement)


def test_salute_enters_and_exits_the_armed_idle_pose():
    idle = rig.ACTION_PLACEMENTS["idle"][0]
    salute = rig.ACTION_PLACEMENTS["saluteWithSaber"]
    assert salute[0] == idle
    assert salute[-1] == idle
    assert len(salute[3].hand_masks) == 2
    assert len(salute[4].hand_masks) == 2
    assert len(salute[5].hand_masks) == 2


def test_loop_angle_ranges_remain_restrained():
    idle_angles = [item.angle_deg for item in rig.ACTION_PLACEMENTS["idle"]]
    right_angles = [item.angle_deg for item in rig.ACTION_PLACEMENTS["moveRight"]]
    left_angles = [item.angle_deg for item in rig.ACTION_PLACEMENTS["moveLeft"]]
    assert max(idle_angles) - min(idle_angles) <= 2
    assert max(right_angles) - min(right_angles) <= 4
    assert max(left_angles) - min(left_angles) <= 4
```

Run it. Expected: FAIL because `ACTION_PLACEMENTS` does not exist.

- [ ] **Step 2: Add the exact placement table to the rig**

Use helper constructors for one-hand and two-hand masks, then define:

```python
def _one(grip, angle):
    return SaberPlacement(grip, angle, (GripMask(grip, (7, 8)),))


def _two(grip, angle):
    return SaberPlacement(
        grip,
        angle,
        (
            GripMask((grip[0] - 5, grip[1]), (7, 8)),
            GripMask((grip[0] + 6, grip[1]), (7, 8)),
        ),
    )


ACTION_PLACEMENTS = {
    "idle": (
        _one((76, 80), -23), _one((76, 79), -23), _one((76, 78), -22),
        _one((76, 78), -22), _one((76, 79), -23), _one((76, 79), -23),
        _one((76, 80), -23), _one((76, 80), -23),
    ),
    "moveRight": (
        _one((70, 80), -25), _one((67, 78), -27), _one((69, 74), -26),
        _one((71, 78), -24), _one((70, 80), -25), _one((67, 78), -27),
        _one((69, 74), -26), _one((71, 78), -24),
    ),
    "moveLeft": (
        _one((122, 80), 25), _one((125, 78), 27), _one((123, 74), 26),
        _one((121, 78), 24), _one((122, 80), 25), _one((125, 78), 27),
        _one((123, 74), 26), _one((121, 78), 24),
    ),
    "saluteWithSaber": (
        _one((76, 80), -23), _one((82, 74), -18), _two((91, 70), -12),
        _two((96, 70), -10), _two((96, 70), -10), _two((96, 70), -10),
        _two((91, 70), -12), _one((84, 75), -18), _one((84, 75), -18),
        _one((76, 80), -23),
    ),
}
```

- [ ] **Step 3: Update the action builder to use weaponless v9 sheets**

Replace the four old asset paths with:

```python
liyingning-resident-saber-idle-sheet-v9.png
liyingning-resident-saber-glide-right-sheet-v9.png
liyingning-resident-saber-glide-left-sheet-v9.png
liyingning-resident-saber-salute-sheet-v9.png
```

Keep the existing 2/4/4/4 pose-to-frame sequencing and durations. Change `_render_pose()` to return the normalized weaponless body frame; add:

```python
def _render_armed_pose(pose: Pose, placement: SaberPlacement, *, x_shift=0, lift=0):
    body = _render_pose(pose, x_shift=x_shift, lift=lift)
    return compose_with_saber(body, placement)
```

Build each action by zipping the existing body-frame sequence with `ACTION_PLACEMENTS[action_name]`. Raise `ValueError` if frame and placement counts differ.

- [ ] **Step 4: Replace obsolete v8 assertions in the pet test**

Remove the assertions that accept flight length `290` and salute length `535`. Import `liyingning_saber_rig` and assert the Task 6 contract instead. Keep the v7 profile test, asymmetric left/right hashes, frame counts, atlas dimensions, magic-circle checks, and builder/package pixel equality test.

- [ ] **Step 5: Run the focused tests and verify GREEN**

```powershell
& .\.venv\Scripts\python.exe -m pytest `
  tests\test_liyingning_saber_rig.py `
  tests\test_liyingning_resident_saber_keyposes.py `
  tests\test_build_liyingning_resident_saber_review.py `
  tests\test_liyingning_resident_saber_actions.py `
  tests\test_liyingning_pet.py -q
```

Expected: all focused tests pass.

- [ ] **Step 6: Build a temporary pack and all previews**

```powershell
& .\.venv\Scripts\python.exe tools\build_liyingning_pet.py `
  --pack-dir tmp\liyingning-resident-saber-pack `
  --preview-dir work\liyingning-preview
```

Expected: temporary `spritesheet.webp`, contact sheet, six light/dark GIFs, scale check, and metrics are written without crossing the footline.

- [ ] **Step 7: Commit the 34-frame composition implementation**

```powershell
git add -- tools/liyingning_saber_rig.py tools/build_liyingning_pet.py tests/test_liyingning_resident_saber_actions.py tests/test_liyingning_pet.py
git commit -m "feat: compose Li Yingning resident saber actions"
```

### Task 7: Review the Complete Animation Before Updating the Formal Pack

**Files:**
- Inspect: `work/liyingning-preview/contact-sheet.jpg`
- Inspect: `work/liyingning-preview/actions-light.gif`
- Inspect: `work/liyingning-preview/actions-dark.gif`
- Inspect: `work/liyingning-preview/actions-light-75.gif`
- Inspect: `work/liyingning-preview/actions-light-125.gif`
- Inspect: `work/liyingning-preview/scale-check.jpg`
- Inspect: `work/liyingning-preview/metrics.json`

**Interfaces:**
- Consumes: the temporary Task 6 pack and previews.
- Produces: approval evidence for the full 34-frame animation set.

- [ ] **Step 1: Inspect contact sheet and all scale variants**

Check every frame for B-face identity, right-hand continuity, complete ring handle and tip, constant visual saber length, stable grip, correct layer order, independent directions, natural low-flight motion, and salute return to the armed idle pose.

- [ ] **Step 2: Inspect both 100% GIFs frame by frame**

Reject any flash, empty-hand frame, saber jump, tip clipping, hand slide, angle discontinuity, breathing detached from the grip, mirrored costume, or limp walking rhythm.

- [ ] **Step 3: Re-run the placement and pet tests after any visual correction**

Only adjust body art, per-frame grip translation, rotation, or hand-mask position. Never change `SABER_LENGTH`, `GRIP_RATIO`, v7 source pixels, B face, or test thresholds.

- [ ] **Step 4: USER REVIEW CHECKPOINT**

Show the contact sheet and both 100% GIFs. Wait for explicit approval before writing the formal bundled resource or installed resource.

### Task 8: Build and Verify the Formal Bundled Pet

**Files:**
- Modify: `src/shiyi_desktop_pet/resources/pets/liyingning/pet.json`
- Modify: `src/shiyi_desktop_pet/resources/pets/liyingning/spritesheet.webp`
- Test: `tests/test_liyingning_pet.py`
- Test: `tests/test_pet_registry.py`
- Test: `tests/test_app.py`

**Interfaces:**
- Consumes: the user-approved Task 7 animations.
- Produces: the formal built-in Li Yingning v3 pet with the same four action IDs and 34 fixed-saber frames.

- [ ] **Step 1: Update the manifest description without changing action IDs or timings**

Change the description to state that the smoke-blue curved saber is held continuously in idle, both flight directions, and the anime-faithful salute. Keep `spriteVersionNumber: 3`, all frame counts, durations, roles, direction fields, weights, and the absence of `mirrorOf` unchanged.

- [ ] **Step 2: Build directly into the bundled pack**

```powershell
& .\.venv\Scripts\python.exe tools\build_liyingning_pet.py
```

- [ ] **Step 3: Run focused pack, registry, and application tests**

```powershell
$env:QT_QPA_PLATFORM='offscreen'
& .\.venv\Scripts\python.exe -m pytest `
  tests\test_liyingning_saber_rig.py `
  tests\test_liyingning_resident_saber_keyposes.py `
  tests\test_build_liyingning_resident_saber_review.py `
  tests\test_liyingning_resident_saber_actions.py `
  tests\test_liyingning_pet.py `
  tests\test_pet_registry.py `
  tests\test_app.py -q
```

- [ ] **Step 4: Run source-mode self-test**

```powershell
& .\.venv\Scripts\python.exe -m shiyi_desktop_pet --self-test
```

Expected: exit code `0`, one JSON object with `"ok": true`, WebP enabled, and `liyingning` listed among built-in pets.

- [ ] **Step 5: Commit the formal bundled pack**

```powershell
git add -- src/shiyi_desktop_pet/resources/pets/liyingning/pet.json src/shiyi_desktop_pet/resources/pets/liyingning/spritesheet.webp
git commit -m "feat: make Li Yingning saber resident in every action"
```

### Task 9: Run Offscreen Runtime QA, Update the Installed Resource, and Verify Equality

**Files:**
- Create: `tmp/liyingning-runtime-qa/runtime-report.json`
- Create: `tmp/liyingning-runtime-qa/runtime-contact-sheet-light.jpg`
- Create: `tmp/liyingning-runtime-qa/runtime-contact-sheet-dark.jpg`
- Backup external installed files under: `backups/liyingning-resident-saber-<timestamp>/`
- Update external installed pack: `C:/Users/23644/AppData/Local/Programs/DesktopCompanion/_internal/resources/pets/liyingning/`

**Interfaces:**
- Consumes: the verified formal bundled pack.
- Produces: runtime sampling evidence, recoverable installed backup, installed/source byte equality, and installed executable self-test evidence.

- [ ] **Step 1: Run runtime QA without taking over the desktop**

```powershell
$env:QT_QPA_PLATFORM='offscreen'
& .\.venv\Scripts\python.exe tools\run_liyingning_runtime_qa.py `
  idle moveRight moveLeft saluteWithSaber `
  --output tmp\liyingning-runtime-qa --samples 12
```

Expected: 48 runtime captures, two contact sheets, and one JSON report. Inspect the light and dark sheets for saber presence in all sampled frames.

- [ ] **Step 2: Resolve and validate exact install targets**

```powershell
$installRoot='C:\Users\23644\AppData\Local\Programs\DesktopCompanion'
$installedPet=Join-Path $installRoot '_internal\resources\pets\liyingning'
$exe=Join-Path $installRoot 'DesktopCompanion.exe'
if(-not (Test-Path -LiteralPath $exe)){ throw "Missing installed executable: $exe" }
if(-not (Test-Path -LiteralPath $installedPet)){ throw "Missing installed pet: $installedPet" }
```

- [ ] **Step 3: Back up installed files before replacement**

```powershell
$stamp=Get-Date -Format 'yyyyMMdd-HHmmss'
$backup=Join-Path (Resolve-Path 'backups').Path "liyingning-resident-saber-$stamp"
New-Item -ItemType Directory -Path $backup | Out-Null
Copy-Item -LiteralPath (Join-Path $installedPet 'pet.json') -Destination $backup
Copy-Item -LiteralPath (Join-Path $installedPet 'spritesheet.webp') -Destination $backup
```

- [ ] **Step 4: Replace the installed pack and preserve process state**

```powershell
$wasRunning=@(Get-Process -Name 'DesktopCompanion' -ErrorAction SilentlyContinue).Count -gt 0
if($wasRunning){
  & $exe --quit-existing
  if($LASTEXITCODE -ne 0){ throw 'Could not request the running app to quit' }
  Get-Process -Name 'DesktopCompanion' -ErrorAction SilentlyContinue | Wait-Process -Timeout 15
}
$source='src\shiyi_desktop_pet\resources\pets\liyingning'
Copy-Item -LiteralPath (Join-Path $source 'pet.json') -Destination $installedPet -Force
Copy-Item -LiteralPath (Join-Path $source 'spritesheet.webp') -Destination $installedPet -Force
if($wasRunning){
  Start-Process -FilePath $exe -ArgumentList '--startup' -WindowStyle Hidden
}
```

- [ ] **Step 5: Verify source/installed hashes and installed self-test**

```powershell
$source='src\shiyi_desktop_pet\resources\pets\liyingning'
foreach($name in @('pet.json','spritesheet.webp')){
  $sourceHash=(Get-FileHash -LiteralPath (Join-Path $source $name) -Algorithm SHA256).Hash
  $installedHash=(Get-FileHash -LiteralPath (Join-Path $installedPet $name) -Algorithm SHA256).Hash
  if($sourceHash -ne $installedHash){ throw "$name installed hash mismatch" }
}
& $exe --self-test
if($LASTEXITCODE -ne 0){ throw 'Installed self-test failed' }
```

Expected: both hashes match and installed self-test reports `"ok": true`.

- [ ] **Step 6: Final verification sweep**

Run all focused tests from Task 8 once more, verify `git status --short` contains no uncommitted files from this plan, and report the installed backup path, source/installed hashes, test count, source self-test, installed self-test, and runtime QA sheet paths.
