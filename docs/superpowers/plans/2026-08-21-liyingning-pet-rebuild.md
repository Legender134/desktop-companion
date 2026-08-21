# Li Yingning Episode 187 Pet Rebuild Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Rebuild the Li Yingning v3 desktop-pet package from Episode 187 evidence, with a sheathed default weapon, natural bilateral movement, an empty-hand salute, and a separately gated saber-draw interaction.

**Architecture:** Preserve all legacy artwork while adding a versioned Episode 187 source tree. Keep the published pet id and v3 runtime contract, but make the canonical builder consume only approved Episode 187 assets and regenerate the two-file package deterministically. Treat art approval, atlas construction, runtime QA, and installation as separate gates.

**Tech Stack:** Python 3, Pillow, PySide6 runtime validators, pytest, DesktopCompanion pet-pack v3, OpenAI image generation for bitmap source art.

**Spec:** `docs/superpowers/specs/2026-08-21-liyingning-pet-rebuild-design.md`

## Global Constraints

- Episode 187 is the highest-priority source for identity, clothing, default weapon state, and salute motion.
- The default weapon is horizontally sheathed at the rear/right waist; the salute uses empty clasped hands.
- The legacy ice-blue curved saber is allowed only in an explicit draw/display interaction after profile revalidation.
- Preserve all current Li Yingning source files; do not overwrite or delete legacy assets.
- Keep pet-pack format v3 and the published pet id `liyingning`.
- The published resource directory contains exactly `pet.json` and `spritesheet.webp`.
- Do not change application runtime code, install the pet, or replace an installed copy in this plan.
- Browser captures are evidence only and must not be cropped into sprite deliverables.
- Keep all task-specific generated review artifacts under ignored `work/liyingning-ep187-preview/`.

## File Map

- `tools/assets/liyingning/rebuild-ep187-v1/evidence-ledger.md`: human-readable source observations and confidence.
- `tools/assets/liyingning/rebuild-ep187-v1/contract.json`: machine-checkable identity, weapon, action, and source-selection contract.
- `tools/assets/liyingning/rebuild-ep187-v1/PROMPT-character-master.md`: reproducible master-art prompt and negative constraints.
- `tools/assets/liyingning/rebuild-ep187-v1/chroma/`: generated magenta-background master and action key poses.
- `tools/assets/liyingning/rebuild-ep187-v1/transparent/`: chroma-removed canonical build inputs.
- `tools/liyingning_ep187_contract.py`: validates and exposes the machine contract to builders and tests.
- `tools/build_liyingning_ep187_review.py`: fixed review/contact-sheet builder for master and action poses.
- `tools/build_liyingning_pet.py`: canonical deterministic atlas and manifest builder, changed to Episode 187 sources.
- `tools/run_liyingning_runtime_qa.py`: existing runtime preview/self-test harness, reused without widening scope unless a test exposes an incompatibility.
- `tests/test_liyingning_ep187_contract.py`: source-contract and source-selection tests.
- `tests/test_build_liyingning_ep187_review.py`: review-builder output tests.
- `tests/test_liyingning_pet.py`: canonical package, atlas, motion, and reproducibility tests.
- `src/shiyi_desktop_pet/resources/pets/liyingning/pet.json`: rebuilt v3 manifest.
- `src/shiyi_desktop_pet/resources/pets/liyingning/spritesheet.webp`: rebuilt transparent atlas.

---

### Task 1: Freeze Episode 187 Evidence and Asset Selection

**Files:**
- Create: `tools/assets/liyingning/rebuild-ep187-v1/evidence-ledger.md`
- Create: `tools/assets/liyingning/rebuild-ep187-v1/contract.json`
- Create: `tools/liyingning_ep187_contract.py`
- Create: `tests/test_liyingning_ep187_contract.py`
- Modify: `tools/assets/liyingning/README.md`

**Interfaces:**
- Consumes: the approved design spec and official Episode 187 observations at approximately 12:15-13:42.
- Produces: `contract.json` plus `load_contract(path: Path = CONTRACT_PATH) -> dict[str, object]`; later builders consume the validated result instead of reading JSON directly.

- [ ] **Step 1: Write the contract test**

```python
from pathlib import Path

import pytest

from tools.liyingning_ep187_contract import load_contract

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "tools/assets/liyingning/rebuild-ep187-v1/contract.json"


def test_ep187_contract_uses_final_episode_states():
    data = load_contract(CONTRACT)
    assert data["sourcePriority"][0]["kind"] == "official_episode"
    assert data["sourcePriority"][0]["episode"] == 187
    assert data["identity"]["expression"] == "cold_composed"
    assert data["weaponStates"]["default"] == "sheathed_horizontal_rear_right"
    assert data["weaponStates"]["salute"] == "sheathed_hands_empty"
    assert data["weaponStates"]["drawSaber"] == "legacy_preview_unsheathed_revalidated"
    assert data["actions"] == ["idle", "moveRight", "moveLeft", "salute", "drawSaber"]
    assert data["candidateLegacyAssets"] == ["liyingning-weapon-reference-v7.png"]


def test_ep187_contract_rejects_unsheathed_default(tmp_path: Path):
    invalid = tmp_path / "contract.json"
    invalid.write_text(CONTRACT.read_text(encoding="utf-8").replace(
        '"sheathed_horizontal_rear_right"', '"unsheathed_resident"'
    ), encoding="utf-8")
    with pytest.raises(ValueError, match="default weapon state"):
        load_contract(invalid)
```

- [ ] **Step 2: Run the test and verify the missing contract fails**

Run: `python -m pytest tests/test_liyingning_ep187_contract.py -v`

Expected: FAIL with `FileNotFoundError` for `rebuild-ep187-v1/contract.json`.

- [ ] **Step 3: Add the evidence ledger and exact JSON contract**

The ledger must record the official URLs, timestamps, observations, allowed use, uncertainty, status, and selection state. The JSON must encode the values asserted above plus the clothing blocks `off_white_left_sleeve`, `teal_right_sleeve`, `brown_chest_armor`, and `yellow_front_sash`. `load_contract()` must reject any default state other than `sheathed_horizontal_rear_right`, any salute state other than `sheathed_hands_empty`, or any action list missing the v3 core roles.

- [ ] **Step 4: Update the source README**

Document that `rebuild-ep187-v1/` is canonical, `chroma/` and `transparent/` at the old root are legacy-preview sources, and the canonical builder writes reviews to `work/liyingning-ep187-preview/`.

- [ ] **Step 5: Run the contract test**

Run: `python -m pytest tests/test_liyingning_ep187_contract.py -v`

Expected: PASS.

- [ ] **Step 6: Commit the contract**

```powershell
git add -- tools/assets/liyingning/rebuild-ep187-v1/evidence-ledger.md tools/assets/liyingning/rebuild-ep187-v1/contract.json tools/liyingning_ep187_contract.py tools/assets/liyingning/README.md tests/test_liyingning_ep187_contract.py
git commit -m "docs: freeze Li Yingning episode 187 contract"
```

---

### Task 2: Generate and Approve the Episode 187 Character Master

**Files:**
- Create: `tools/assets/liyingning/rebuild-ep187-v1/PROMPT-character-master.md`
- Create: `tools/assets/liyingning/rebuild-ep187-v1/chroma/liyingning-ep187-master-v1.png`
- Create: `tools/assets/liyingning/rebuild-ep187-v1/transparent/liyingning-ep187-master-v1.png`
- Create: `tools/build_liyingning_ep187_review.py`
- Create: `tests/test_build_liyingning_ep187_review.py`
- Generate: `work/liyingning-ep187-preview/master-review-v1.jpg`

**Interfaces:**
- Consumes: Task 1 identity and default-weapon contract plus the official full-body, face, hair, and salute observations.
- Produces: one approved transparent full-body master named `liyingning-ep187-master-v1.png`; all action generation uses this exact identity anchor.

- [ ] **Step 1: Write the review-builder test**

```python
from pathlib import Path
import subprocess
import sys

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/build_liyingning_ep187_review.py"
OUTPUT = ROOT / "work/liyingning-ep187-preview/master-review-v1.jpg"


def test_ep187_master_review_has_identity_and_scale_panels():
    result = subprocess.run([sys.executable, str(SCRIPT), "master"], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    with Image.open(OUTPUT) as image:
        assert image.size == (1600, 600)
```

- [ ] **Step 2: Run the test and verify it fails**

Run: `python -m pytest tests/test_build_liyingning_ep187_review.py -v`

Expected: FAIL because `tools/build_liyingning_ep187_review.py` does not exist.

- [ ] **Step 3: Write the reproducible master prompt**

The prompt must require a transparent-ready magenta background, full body, front three-quarter neutral stance, cold composed adult face, Episode 187 hairstyle and asymmetrical outfit, and the horizontal sheathed weapon. It must forbid chibi proportions, sweet smiles, oversized eyes, exposed ice-blue blade, extra weapons, cropped feet, text, and contact sheets.

- [ ] **Step 4: Generate one master candidate and show it immediately**

Generate a single 1536px-or-larger candidate from the official-reference description. Display it directly in chat before further art. If it fails identity, anatomy, costume blocks, or the sheathed-weapon state, regenerate at most two focused revisions before selecting the best.

- [ ] **Step 5: Remove the chroma key and validate transparency**

Run the repository chroma-removal helper against the selected source and write only the transparent result to the canonical transparent directory. Verify RGBA mode, non-opaque alpha, complete feet, and no magenta fringe wider than one pixel at 200% inspection.

- [ ] **Step 6: Implement the fixed review builder**

The `master` mode must render five 320x300 panels on light, dark, and checkerboard backgrounds, plus a face/hair crop and a 192x208 runtime-scale panel, and save a 1600x600 JPEG.

- [ ] **Step 7: Run the master review test and visual gate**

Run: `python -m pytest tests/test_build_liyingning_ep187_review.py -v`

Run: `python tools/build_liyingning_ep187_review.py master`

Expected: PASS and a readable master at both source and runtime scale. Reject the master if the face reads cute/childlike, the right teal shoulder is missing, the weapon is exposed, or either foot is clipped.

- [ ] **Step 8: Commit the approved master and review tooling**

```powershell
git add -- tools/assets/liyingning/rebuild-ep187-v1/PROMPT-character-master.md tools/assets/liyingning/rebuild-ep187-v1/chroma/liyingning-ep187-master-v1.png tools/assets/liyingning/rebuild-ep187-v1/transparent/liyingning-ep187-master-v1.png tools/build_liyingning_ep187_review.py tests/test_build_liyingning_ep187_review.py
git commit -m "art: add Li Yingning episode 187 master"
```

---

### Task 3: Build Independent Key Poses for Core Actions

**Files:**
- Create: `tools/assets/liyingning/rebuild-ep187-v1/chroma/liyingning-ep187-idle-open-v1.png`
- Create: `tools/assets/liyingning/rebuild-ep187-v1/chroma/liyingning-ep187-idle-blink-v1.png`
- Create: `tools/assets/liyingning/rebuild-ep187-v1/chroma/liyingning-ep187-move-right-{contact,pass,high,push}-v1.png`
- Create: `tools/assets/liyingning/rebuild-ep187-v1/chroma/liyingning-ep187-move-left-{contact,pass,high,push}-v1.png`
- Create: `tools/assets/liyingning/rebuild-ep187-v1/chroma/liyingning-ep187-salute-{ready,join,bow,hold,recover}-v1.png`
- Create matching files under: `tools/assets/liyingning/rebuild-ep187-v1/transparent/`
- Create: `tests/test_liyingning_ep187_assets.py`
- Generate: `work/liyingning-ep187-preview/core-keyposes-v1.jpg`

**Interfaces:**
- Consumes: the approved master from Task 2.
- Produces: 15 canonical transparent key poses with a constant identity, outfit, sheathed weapon, foot scale, and hand anatomy.

- [ ] **Step 1: Write failing asset-integrity tests**

```python
from pathlib import Path

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "tools/assets/liyingning/rebuild-ep187-v1/transparent"


def test_core_keyposes_are_transparent_full_body_images():
    expected = {
        "liyingning-ep187-idle-open-v1.png",
        "liyingning-ep187-idle-blink-v1.png",
        *{f"liyingning-ep187-move-{direction}-{phase}-v1.png" for direction in ("right", "left") for phase in ("contact", "pass", "high", "push")},
        *{f"liyingning-ep187-salute-{phase}-v1.png" for phase in ("ready", "join", "bow", "hold", "recover")},
    }
    for name in expected:
        with Image.open(ASSETS / name) as source:
            image = source.convert("RGBA")
        assert image.width >= 1024 and image.height >= 1024
        assert image.getchannel("A").getextrema()[0] == 0
        assert image.getchannel("A").getbbox() is not None
```

- [ ] **Step 2: Run the asset test and verify missing files fail**

Run: `python -m pytest tests/test_liyingning_ep187_assets.py -v`

Expected: FAIL on the first missing key-pose image.

- [ ] **Step 3: Generate idle and bilateral walk key poses**

Use the approved master as the identity reference. Draw right and left movement independently. Preserve the horizontal sheath, vary opposing arm/leg motion and hip rotation, and keep foot contacts physically plausible. Do not mirror one direction and do not use whole-character translation as motion.

- [ ] **Step 4: Generate the empty-hand salute key poses**

Create `ready`, `join`, `bow`, `hold`, and `recover` from Episode 187. Both hands meet in front of the chest; the weapon remains sheathed at the rear/right waist and never appears between the hands.

- [ ] **Step 5: Remove chroma and run integrity tests**

Run: `python -m pytest tests/test_liyingning_ep187_assets.py -v`

Expected: PASS.

- [ ] **Step 6: Extend the review builder with `core` mode**

Render each source at source scale and 192x208 runtime scale, with separate rows for idle, right walk, left walk, and salute. Save `core-keyposes-v1.jpg`; reject hand-to-weapon collisions, changing sheath length, mismatched face identity, foot sliding, or asymmetric body scale.

- [ ] **Step 7: Commit the core key poses**

```powershell
git add -- tools/assets/liyingning/rebuild-ep187-v1/chroma tools/assets/liyingning/rebuild-ep187-v1/transparent tests/test_liyingning_ep187_assets.py tools/build_liyingning_ep187_review.py
git commit -m "art: add Li Yingning episode 187 key poses"
```

---

### Task 4: Revalidate and Draw the Saber Interaction

**Files:**
- Create: `tools/assets/liyingning/rebuild-ep187-v1/chroma/liyingning-ep187-draw-saber-{ready,grip,draw,clear,display,return}-v1.png`
- Create matching files under: `tools/assets/liyingning/rebuild-ep187-v1/transparent/`
- Modify: `tests/test_liyingning_ep187_assets.py`
- Generate: `work/liyingning-ep187-preview/draw-saber-keyposes-v1.jpg`

**Interfaces:**
- Consumes: the Task 1 selection of legacy `liyingning-weapon-reference-v7.png`, the Task 2 master, and the Task 3 sheathed-state anatomy.
- Produces: six forward draw/display poses using one continuous anatomical hand and one fixed saber profile.

- [ ] **Step 1: Extend the asset test with draw-pose names**

Add the six exact filenames to the expected set and assert every draw pose contains opaque pixels in both the upper handle region and lower blade region.

- [ ] **Step 2: Run the focused test and verify it fails**

Run: `python -m pytest tests/test_liyingning_ep187_assets.py -v`

Expected: FAIL on the first missing draw pose.

- [ ] **Step 3: Revalidate the selected saber profile**

Compare v7 against the official old-preview full profile and tip frames. Record allowed deviations in the evidence ledger. Reject it if the lattice handle, shoulder transition, S-curve, or lower-right taper no longer matches; create v8 only if a material mismatch is found.

- [ ] **Step 4: Generate six independent transition poses**

Keep the same gripping hand throughout. The saber must not shorten, thicken, swap sides, or pass through the sleeve. Use an independent `clear` pose rather than interpolating across the sheath/blade topology change.

- [ ] **Step 5: Remove chroma, run tests, and build the review**

Run: `python -m pytest tests/test_liyingning_ep187_assets.py -v`

Run: `python tools/build_liyingning_ep187_review.py draw-saber`

Expected: PASS and a review image with a fixed blade profile and believable hand contact.

- [ ] **Step 6: Commit the saber interaction**

```powershell
git add -- tools/assets/liyingning/rebuild-ep187-v1 tests/test_liyingning_ep187_assets.py
git commit -m "art: add Li Yingning saber draw interaction"
```

---

### Task 5: Rebuild the Canonical v3 Atlas and Manifest

**Files:**
- Modify: `tools/build_liyingning_pet.py`
- Modify: `tests/test_liyingning_pet.py`
- Modify: `src/shiyi_desktop_pet/resources/pets/liyingning/pet.json`
- Modify: `src/shiyi_desktop_pet/resources/pets/liyingning/spritesheet.webp`
- Generate: `work/liyingning-ep187-preview/atlas-contact-v1.jpg`

**Interfaces:**
- Consumes: approved transparent sources from Tasks 2-4.
- Produces: a deterministic 2304x1040 lossless WebP atlas with 192x208 cells and five v3 actions: `idle`, `moveRight`, `moveLeft`, `salute`, and `drawSaber`.

- [ ] **Step 1: Replace legacy package expectations with Episode 187 expectations**

```python
def test_liyingning_builtin_pack_matches_episode187_contract():
    catalog = AnimationCatalog.load_pet("liyingning")
    assert catalog.atlas_size == (2304, 1040)
    assert set(catalog.action_ids) == {"idle", "moveRight", "moveLeft", "salute", "drawSaber"}
    assert len(catalog.frames("idle")) == 8
    assert len(catalog.frames("moveRight")) == 8
    assert len(catalog.frames("moveLeft")) == 8
    assert len(catalog.frames("salute")) == 10
    assert len(catalog.frames("drawSaber")) == 12
    assert dict(catalog.action_menu_items())["抱拳拜见"] == "salute"
    assert dict(catalog.action_menu_items())["化刀出鞘"] == "drawSaber"
```

- [ ] **Step 2: Run the focused package test and verify old-package failure**

Run: `python -m pytest tests/test_liyingning_pet.py -v`

Expected: FAIL because the current package is 2304x832 and exposes `saluteWithSaber`.

- [ ] **Step 3: Update the canonical builder**

Set `ASSET_ROOT` to `tools/assets/liyingning/rebuild-ep187-v1/transparent`, use 12 columns and 5 rows, render the five action rows, and construct motion from the independent key poses. Use exact forward/reverse paths for salute and draw return, but do not synthesize new topology-changing poses.

- [ ] **Step 4: Write the Episode 187 manifest**

Use labels `静候前辈`, `轻步向右`, `轻步向左`, `抱拳拜见`, and `化刀出鞘`. Mark the first three as looping; mark both interactions as non-looping with cooldowns. Describe the Episode 187 clothing and sheathed default state without claiming the old preview salute is in the final episode.

- [ ] **Step 5: Generate the package and previews**

Run: `python tools/build_liyingning_pet.py`

Expected: `pet.json`, `spritesheet.webp`, per-action WebP previews, a light/dark contact sheet, and 75%/100%/125% scale panels.

- [ ] **Step 6: Run focused builder and package tests**

Run: `python -m pytest tests/test_liyingning_ep187_contract.py tests/test_liyingning_ep187_assets.py tests/test_build_liyingning_ep187_review.py tests/test_liyingning_pet.py -v`

Expected: PASS, including deterministic pixel reproduction and distinct right/left frame hashes.

- [ ] **Step 7: Commit the rebuilt package**

```powershell
git add -- tools/build_liyingning_pet.py tests/test_liyingning_pet.py src/shiyi_desktop_pet/resources/pets/liyingning/pet.json src/shiyi_desktop_pet/resources/pets/liyingning/spritesheet.webp
git commit -m "feat: rebuild Li Yingning episode 187 pet"
```

---

### Task 6: Run Runtime QA and Final Review

**Files:**
- Modify only if a verified incompatibility requires it: `tools/run_liyingning_runtime_qa.py`
- Generate: `work/liyingning-ep187-preview/runtime-qa/`
- Generate: `work/liyingning-ep187-preview/final-review-v1.jpg`
- Generate: `work/liyingning-ep187-preview/final-review-v1.webp`

**Interfaces:**
- Consumes: the Task 5 two-file v3 package.
- Produces: verification evidence and an installation-ready package; it does not install anything.

- [ ] **Step 1: Run schema and resource tests**

Run: `python -m pytest tests/test_resource_contract.py tests/test_pet_registry.py tests/test_animation_catalog.py tests/test_liyingning_pet.py -v`

Expected: PASS.

- [ ] **Step 2: Run the full relevant test set**

Run: `python -m pytest tests/test_liyingning_ep187_contract.py tests/test_liyingning_ep187_assets.py tests/test_build_liyingning_ep187_review.py tests/test_liyingning_character_master.py tests/test_liyingning_cold_face_variants.py tests/test_liyingning_pet.py tests/test_resource_contract.py tests/test_pet_registry.py tests/test_animation_catalog.py -v`

Expected: PASS. If legacy master-variant tests intentionally target superseded assets, update their scope to assert archival availability rather than canonical selection.

- [ ] **Step 3: Run package self-test and runtime QA**

Run: `python tools/run_liyingning_runtime_qa.py --self-test`

Run: `python tools/run_liyingning_runtime_qa.py --output work/liyingning-ep187-preview/runtime-qa`

Expected: all actions load, transparent rendering succeeds, menu labels resolve, motion roles are recognized, and no runtime exception is recorded.

- [ ] **Step 4: Inspect final review evidence**

Check identity consistency, face readability, horizontal sheath continuity, empty-hand salute, fixed saber profile, gripping hand, bilateral foot contacts, alpha edges, and 75%/100%/125% presentation. Any material defect returns to the owning task rather than being hidden with interpolation.

- [ ] **Step 5: Verify exact final diff and local-only inventory**

Run: `git status --short`

Run: `git diff --name-status 8300d9c..HEAD`

Run: `git diff --stat 8300d9c..HEAD`

Confirm the task diff contains only the design, plan, Li Yingning source assets, Li Yingning tools/tests, and the two published package files. Classify generated `work/` previews as keep or cleanup candidates without deleting them.

- [ ] **Step 6: Stop before installation**

Report hashes for `pet.json` and `spritesheet.webp`, verification results, retained legacy assets, and local-only review artifacts. Request separate authorization before backing up or replacing any installed pet.
