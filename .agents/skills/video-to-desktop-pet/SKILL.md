---
name: video-to-desktop-pet
description: >-
  End-to-end automated production pipeline for high-definition, zero-jitter,
  audio-synced, multi-form DesktopCompanion pets (unified canonical format,
  spriteVersionNumber 4 + schemas/pet-pack.schema.json) from character research
  and 4K official references using GPT-Image 2.6, Google Flow (Omni 1.2 Flash
  first-and-last-frame locked 4K HD upscale), tools.pet_pipeline, and Fusion UI
  visual QA. Use whenever creating a new desktop pet, adding video-driven
  actions/forms/sequences or synced SFX, or batch-producing donghua/anime pets.
---

# Video-Driven DesktopCompanion Pet Production Pipeline (Standard Operating Procedure)

Produce studio-grade, zero-jitter, audio-synced, multi-form DesktopCompanion pets in the **single unified canonical pet-pack format** (`spriteVersionNumber: 4`, validated against `schemas/pet-pack.schema.json` and `docs/pet-pack-format.md`) with repeatable automation, faithful first-hand character research, full Fusion UI compatibility, and only **2 clean user approval gates** before preview delivery.

---

## Scope, Format & Safety Rules

- **Single Canonical Format**: Legacy v2/v3 formats are permanently retired. Every pet pack outputs one directory `out/<pet_id>/` containing `pet.json`, `spritesheet.webp`, and optional `audio_<action>.wav` files.
- **Directory & ID Lock**: Isolate every character inside `work/pet-runs/<pet_id>/`. Keep `pet_id` (lowercase ASCII start, `[a-z][A-Za-z0-9]{0,63}`) identical to the package-root folder name (`out/<pet_id>/`).
- **Runtime Hard Limits**: Total decoded pixels across all atlases ≤ **50,000,000 px**; encoded `spritesheet.webp` ≤ **32 MiB**; `pet.json` ≤ **64 KiB**; action frame count `1–512` (`gaze`: `16`/`32`/`64`).
  - **Recommended Cell Sizes**:
    - Rich multi-form 4K packs (15–35 actions, e.g., Song Yu): **`296×382`** (`columns_per_row: 14` or `8`), keeping decoded atlas comfortably inside the 50M-pixel ceiling while staying razor-sharp at `100%–150%`.
    - Compact single-form packs (2–8 actions): **`420×540`** (`columns_per_row: 8`).
- **Zero Unauthorized Side Effects**: **Never** install into `%APPDATA%\DesktopCompanion\pets\`, modify `src/shiyi_desktop_pet/resources/pets/`, rebuild the installer, commit, or push unless explicitly authorized by the user. Always deliver first via isolated `work/pet-runs/<pet_id>/preview_pets/` + generated double-click `.bat` launcher.
- **Mandatory Primary Brain QA**: Primary Brain MUST directly inspect via `read_file`: (a) standing master(s) vs official 4K refs, (b) every action's dark/light contact sheet & 1:1 hero strip, (c) every extracted audio clip, and (d) real 2× Qt UI preview renders (popover + Hub gallery) before declaring PASS.

---

## Stage 0 · Pre-Production Character Research & Choreography Dossier (**Gate #1**)

Long-running linear stories (e.g., 《凡人修仙传》) evolve character faces, outfits, CGI models, and signature props across arcs. **Never skip first-hand research or mix eras.**

1. Scaffold the isolated run directory (`character_dossier.md`, `pet_spec.yaml`, `state.json`, `refs_4k/`, `videos/`, `cache/`, `out/`):
   ```powershell
   .\.venv\Scripts\python.exe -m tools.pet_pipeline init --id <pet_id> --name "<显示名>" --interaction-key <action_key> --interaction-label "<动作名>"
   ```
2. **First-Hand Video Research (Mandatory — Never Invent Weapons or Generic Actions)**:
   - Never rely solely on text summaries. Dispatch the `browser` subagent to Bilibili to inspect high-view official compilations, highlight reels, and combat clips (strictly excluding AI-synthesized fan videos).
   - Capture real on-screen screenshots of every iconic gesture, signature prop, and **actual canon weapon/treasure visibly held on screen** into `refs_4k_actions/`. Always honor the real on-screen prop.
3. Complete `work/pet-runs/<pet_id>/character_dossier.md` following [Character Dossier Template](./references/character-dossier-template.md):
   - **Linear Growth & Era Lock**: Map major arcs/CGI upgrades; lock 1 canonical era/outfit (plus optional secondary forms for multi-form `forms` + `transformations`).
   - **Visual Identity Sheet (Single Source of Truth)**: Exact face/eye color, hair ornaments, layered costume, footwear, and **explicit screen-side asymmetry (`viewer's LEFT` vs `viewer's RIGHT`)**.
   - **Body Language & Anti-OOC Guard**: Neutral stance, hand habit, expression tone, and forbidden out-of-character gestures.
   - **Forms, Sequences & Action Plan (Fusion UI Ready)**:
     - Define concise single-line Chinese `forms.<key>.label` (3–8 chars, fits popover pill without wrapping, e.g., `白凤常服态`, `紫银宝莲铃御宝态`, `大殿抚古筝态`).
     - Separate **persistent forms** (`transformations`: `enterAction` → `residentActions` → `exitAction`) from **one-shot performances** (`sequences`: e.g., `flightSortie`, `dunguangDash`, `bellFlightSortie`).
     - Plan audio sync (`idle`: `audio: false`; signature interactions / summon / dismiss / burst: `audio: true`).
   - **4K Daylight Reference Shot List**: Pinpoint 2–3 exact daylight episodes/timestamps with unobstructed front face, full-body standing shots, and weapon/prop close-ups.
4. **User Approval Gate #1**: Present `character_dossier.md` (with embedded on-screen evidence screenshots) as a user-facing artifact (`RequestFeedback: true`). Proceed to Stage 1 only after approval.

---

## Stage 1 · Capture 4K Official Daylight References

1. Capture **daylight, straight-on front face + full-body standing** 4K screenshots from official episodes into `work/pet-runs/<pet_id>/refs_4k/`:
   - `ref_front_face.png`: unobstructed straight-on front face in clean neutral daylight (avoid blue/night lighting or heavy filters).
   - `ref_fullbody.png`: full-body standing shot showing exact silhouette, footwear, waist ornaments, and left/right asymmetry.
   - `ref_weapon.png` / `ref_prop.png` (optional): clear close-ups of canon weapons/treasures/instruments.
2. Crop clean character regions (strip player chrome/subtitles) and reconcile any newly discovered fine details back into `character_dossier.md`.

---

## Stage 2 · Generate Donghua-Exact Keyframe Masters & Seamless 9:16 Pad (**Gate #2**)

1. Generate the full-body neutral standing master (**Pose A**) with `gpt_image_generate` (`gpt-image-2.6-sunburst`), passing `refs_4k/*.png` as multi-image references and copying visual facts verbatim from `character_dossier.md` into Template #1 of [Prompt Templates](./references/prompt-templates.md).
   - Background MUST be completely flat, unlit, solid matte neutral gray (`#9B9EA6`–`#A5A8B0`), zero floor shadow, zero gradient, zero rim bleed.
   - Frame the character cleanly upright so `iconFrame` (`row: 0, column: 0`) produces a crisp head-and-shoulder avatar AND full-body `FigurePlate` preview in the Fusion UI (`PetPreviewStore`).
2. **User Approval Gate #2**: Inspect Pose A via `read_file`, present side-by-side against `refs_4k/*.png`, and get user approval before spending Google Flow credits.
3. Seamlessly pad Pose A to `1080×1920` (edge-pixel clamping) and stage a copy in `%TEMP%` for `chrome-devtools`:
   ```powershell
   .\.venv\Scripts\python.exe -m tools.pet_pipeline pad-9x16 `
     --input work/pet-runs/<pet_id>/<pet_id>-master.png `
     --output work/pet-runs/<pet_id>/<pet_id>-master-9x16.png `
     --stage-temp
   ```
4. **Additional Form / Flight Keyframes (Pose B Armed / Pose C Seated / Pose F Flight)**:
   - Never ask Google Flow to invent a canon weapon or alternate outfit from text alone. Generate each keyframe from **approved Pose A + 4K official prop reference** via `gpt_image_generate` on the exact same matte gray background.
   - After approval, lock each secondary keyframe's footline, X-anchor, and scale onto Pose A (`1080×1920`) and stage into `%TEMP%`:
     ```powershell
     .\.venv\Scripts\python.exe -m tools.pet_pipeline align-keyframe `
       --base work/pet-runs/<pet_id>/<pet_id>-master-9x16.png `
       --target work/pet-runs/<pet_id>/<pet_id>-armed-raw.png `
       --output work/pet-runs/<pet_id>/<pet_id>-armed-9x16.png `
       --stage-temp
     ```

---

## Stage 3 · Generate First/Last-Frame Locked 4K Videos in Google Flow

Follow [Google Flow Automation Runbook](./references/google-flow-automation.md) and [Prompt Templates](./references/prompt-templates.md):

1. Upload `%TEMP%\<pet_id>-*-9x16.png` into `https://flow.google.com/` via `chrome-devtools` `upload_file` (do NOT use the built-in `browser` subagent for Flow uploads).
2. Lock BOTH **First Frame** and **Last Frame** in `9:16` Portrait (`Omni 1.2 Flash`) to ensure seamless loops (`A → A`, `B → B`, `F → F`) or exact form/flight bridges (`A → B`, `B → A`, `A → F`, `F → A`).
3. **Canonical Action & Flight Standards (Benchmarked Against `songyu` & `nangongwan`)**:
   - **Default `idle` (`A → A`)**: gentle breathing, natural blink, soft breeze billowing sleeves/skirt/hair (`audio: false`, `show_in_menu: true`).
   - **Cultivator Wind-Glide Flight (`moveRight` / `moveLeft`, `role: move`, `autoplayWeight: 19`, `mirrorOf: moveRight`)**:
     - Cultivators fly (`御风飞行`) — never ground-walk. Grounded/seated special forms (e.g., guzheng/rooftop) set `autoplayWeight: 0` on dummy `move` aliases and `showInMenu: false` so wandering automatically pauses in that form.
     - **Full-Proportion 3D Human vs Chibi Physics**: For realistic full-height 3D characters (e.g., Song Yu), keep **head, torso, arms, and tucked poised legs rock-steady** (`head/torso Y-drift ≤ 3.5 px`, zero bobbing/kicking) while rushing headwind billows hair, wide sleeves, and skirt backward (`≥ 8%` pixels moving, `12–16%` ideal). Never use global `"ZERO MOTION / COMPLETELY STILL"` freeze wording. Reserve vertical bobbing strictly for chibi characters (like Nangong Wan).
     - **Fast Standing ↔ Flight Transitions**: Keep `takeoffRight` (`A → F`) & `landRight` (`F → A`) snappy (`12 frames @ 33ms ≈ 0.40s`), declare `takeoffAction` / `landAction` on `moveRight` (and `mirrorOf` left variants `takeoffLeft` / `landLeft` on `moveLeft`), and set `show_in_menu: false` on takeoff/land helpers.
   - **Ultra-Fast Direct Flash-to-Light 遁光 (`burstRight` / `burstLeft`, `role: burstMove`, `repeatCount: 1`)**:
     - Start & end directly in flight pose (`F → F`, e.g., `14 frames`, total `~0.55s–0.65s`, `travelStartFrame: 2`, `travelEndFrame: 9`, `travelDistanceRatio: 0.5`, `minDistance: 280`, `maxVerticalRatio: 0.1`, `autoplayWeight: 3`, `cooldownMs: 35000`, `audio: true`, `burstLeft` uses `mirrorOf: burstRight`).
     - Instant silhouette flash → cohesive luminous comet streak → clean flash back into body. Always un-premultiply studio gray backdrop contamination on luminous comet frames so dark and light desktops both stay halo-free.
   - **Sequences (`sequences`) & Real Screen Movement**:
     - Declare reusable scripted showcases (`flightSortie`, `dunguangDash`, `bellFlightSortie`, etc.) in `pet_spec.yaml`.
     - The runtime automatically translates `role: "move"` and `role: "burstMove"` steps smoothly across the real screen AND automatically mirrors them leftward near the right screen edge whenever matching `mirrorOf` left actions exist!
   - **Single-Form Props & Multi-Form Transformations**:
     - Props follow the **Precision Hand-Guided Object Lifecycle** (screen-side anchor, in-palm materialize, shrink-in-place dismissal, 100% glow extinguish before returning to idle).
     - Persistent forms map to `forms` + `transformations` (`enterAction`, `residentActions`, `exitAction`, `minDurationMs`, `maxDurationMs`, `showInMenu: true`) — automatically compatible with Fusion UI's separated **形态 / 演出** sections, **`全部形态`** cross-form action browsing, and **`直接切换` / `完整过渡`** (`form_switch_mode`).
4. **Menu Visibility Discipline (`show_in_menu`)**:
   - `true`: real player-clickable interactions, default `idle`, wandering `moveRight`/`moveLeft`, `burstRight`/`burstLeft`.
   - `false`: internal helpers — `takeoff*`/`land*`, `flightCruise*`, `enter*`/`exit*`, non-default form `idle`, grounded-form dummy `move*`.
5. **Max-Quality Google Flow Policy (Credits Are Abundant — Never Skimp)**:
   - **Always prioritize maximum visual fidelity over credit savings.** Use the highest-quality generation mode available in Flow (prefer Quality/High-Quality over Fast whenever supported for the chosen frame-locked mode).
   - For complex choreography (wind-glide flight, 遁光 burst, prop summon/dismissal, weapon/instrument forms), generate **2–4 candidate takes** and cherry-pick the absolute cleanest take (sharp face likeness, 5-finger anatomy, clean prop physics, vibrant cloth wind). **Re-roll immediately** on any defect — never settle for a "good enough" take to save credits.
   - **Mandatory `4K 已高清重塑`** (`2160×3840`, 24fps, 48kHz stereo, 50 credits) for EVERY winning final clip — never downgrade final production assets to 1080p/720p. Trigger 4K upscales **sequentially one job at a time** (Flow rejects concurrent upscale jobs), and move `*_4k.mp4` into `work/pet-runs/<pet_id>/videos/`.

---

## Stage 4 · Automated Matting, Zero-Jitter Alignment, Audio Sync & Unified Packing

Run the single unified CLI (no `--format` flag — always emits the canonical `spriteVersionNumber: 4` pack into `out/<pet_id>/`):

```powershell
.\.venv\Scripts\python.exe -m tools.pet_pipeline build --spec work/pet-runs/<pet_id>/pet_spec.yaml
```

What `build` performs automatically:
- **Extraction**: FFmpeg sampling with SHA-256 cache and `loop_close` duplicate-tail exclusion.
- **Matting**: `isnet-anime` + corner-sampled uniform BG despill + connected-component dust removal + 4-corner alpha zeroing + content-signature cache.
- **Zero-Jitter Alignment (`fixed_camera`)**: Computes ONE global union-envelope crop & premultiplied-alpha LANCZOS scale across grounded actions (`allow_vertical_motion: false`) + boot-ROI `cv2.phaseCorrelate` drift audit (`≤ 1.5 px`).
- **Audio Sync**: For `audio: true` actions, extracts Flow stereo audio, applies pitch-preserving `atempo` matching exact `sum(frame_durations)` duration, normalizes to `-16 LUFS` with `40ms / 80ms` fades, and writes `audio_<action>.wav` + `audio` / `audioVolume` / `audioLoop` into `pet.json`.
- **Canonical Validation**: Draft 2020-12 JSON Schema (`schemas/pet-pack.schema.json`), Pillow RGBA decode, Qt `QImage` WebP decode, dark/light/checker contact sheets (`out/qa/*_sheet_*.png`), and 24-bit RGBA animated `.webp` previews.

> **Audio-Sync Pacing Rule**: Flow clips are ~`7.92s`. For `audio: true` interaction/transformation actions, target `frame_count * frame_ms` around **`5.2s–6.5s`** (e.g., `28 × 200ms = 5.60s` or `40 × 145ms = 5.80s`, `atempo ≈ 1.37–1.41×`) so motion and SFX both feel graceful and pitch-natural.

---

## Stage 5 · Primary Brain Visual, Audio & Runtime QA Gate

1. Stage the clean isolated preview, verify live `PetRegistry` → `AnimationCatalog` + `PetPreviewStore` admission, export the 1:1 hero strip, and generate the double-click `.bat` launcher:
   ```powershell
   .\.venv\Scripts\python.exe -m tools.pet_pipeline stage-preview --spec work/pet-runs/<pet_id>/pet_spec.yaml
   ```
2. **Mandatory Visual Inspection (`read_file`)**:
   - Inspect `out/qa/<action>_sheet_dark.png` (and `*_light.png` for luminous FX/遁光) for every video action: verify likeness vs `character_dossier.md`, 5-finger hands, clean prop summon/dismissal, 0 gray halo, 0 clipping.
   - Inspect `out/qa/hero_strip_1to1.png` for 1:1 desktop crispness.
3. **Mandatory Audio Audit (`read_file`)**:
   - Convert `out/<pet_id>/audio_<action>.wav` to temp MP3 and listen directly via `read_file` to confirm clean SFX, natural tempo, and zero pops/noise.
4. **Preview Delivery**:
   - Present **24-bit RGBA animated `.webp`** previews (never 256-color `.gif`) and `hero_strip_1to1.png` in a user-facing artifact (copying media into the artifact directory first).
   - Hand off `work/pet-runs/<pet_id>/启动<显示名>预览.bat` so the user can test immediately on their visible Windows desktop (`WinSta0\Default`). Never launch GUI windows directly from agent shell (`WinSta0\exebox-*`).

---

## Stage 6 · Optional Promotion to Bundled Release (Only After Explicit User Authorization)

Execute this stage **only** when the user explicitly asks to bundle the approved pet into the main application and upgrade their local installation:

1. **Install into Bundled Resources & Clean Overrides**:
   - Copy validated `out/<pet_id>/` into `src/shiyi_desktop_pet/resources/pets/<pet_id>/`.
   - **Delete any stale user override** at `%APPDATA%\DesktopCompanion\pets\<pet_id>` so `PetRegistry` never hits a duplicate pet ID conflict.
   - Optionally register curated form accent colors in `src/shiyi_desktop_pet/ui/theme.py` (`PET_ACCENTS`, optional — new pets automatically sample `dominant_color` if omitted).
   - Update resource file inventory assertions in `tests/test_packaging.py` / `tests/conftest.py` (do NOT add stray non-pet files to `resources/`).
2. **Fusion UI Visual Audit (`read_file`)**:
   - Render 2× offscreen Qt screenshots of the new pet in right-click popover (dark & light, single-form + `全部形态`) and Hub「灵伴馆」(full-body `FigurePlate`) +「动作与罗盘」, and verify single-line form badges, clean avatar/full-body framing, and zero helper-clip leakage.
3. **Automated Test Verification (Scoped `offscreen`)**:
   ```powershell
   $env:QT_QPA_PLATFORM = 'offscreen'
   .\.venv\Scripts\python.exe -m shiyi_desktop_pet --self-test
   .\.venv\Scripts\python.exe -m pytest tests/test_packaging.py tests/test_pet_registry.py tests/test_animation_catalog.py tests/test_sequence_motion.py tests/test_form_switching.py tests/test_multiform_ui.py tests/test_ui_surfaces.py tests/test_action_audio.py -q
   ```
4. **Clean Build, Frozen Smoke, Installer & Silent Local Upgrade (CRITICAL: Unset `QT_QPA_PLATFORM`!)**:
   - **NEVER** leave `QT_QPA_PLATFORM=offscreen` set when running frozen exe or Inno Setup — the frozen bundle only ships `qwindows.dll`, and Inno Setup's `PrepareToInstall` (`ExistingExe --quit-existing`) will hang on a hidden error dialog if `QT_QPA_PLATFORM=offscreen` leaks!
   ```powershell
   Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
   .\.venv\Scripts\python.exe -m PyInstaller --clean --noconfirm packaging\DesktopCompanion.spec
   .\.venv\Scripts\python.exe -m pytest tests/integration/test_frozen_smoke.py -s -q
   & 'C:\Users\23644\AppData\Local\Programs\Inno Setup 6\ISCC.exe' packaging\installer.iss
   Get-Process -Name DesktopCompanion -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
   Start-Process -FilePath 'artifacts\桌面灵伴安装程序.exe' -ArgumentList '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART' -Wait -PassThru
   Get-Process -Name DesktopCompanion -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
   ```
   - Confirm `INSTALLER_EXIT_CODE=0`, `RUNNING_COUNT=0`, and installed `C:\Users\23644\AppData\Local\Programs\DesktopCompanion\DesktopCompanion.exe --self-test` returns `ok: true` listing the new pet.
   - Never `git commit` or `git push` unless explicitly requested.
