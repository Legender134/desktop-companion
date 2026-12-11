---
name: video-to-desktop-pet
description: >-
  End-to-end automated production pipeline for DesktopCompanion pets (v3.8.2+
  decoupled 3-tier architecture, spriteVersionNumber 4 + pet-pack.schema.json)
  from exhaustive official character/voice research and 4K references using
  GPT-Image 2.6 + Gemini dual-model keyframe competition, Google Flow (Omni 1.2
  Flash locked 4K upscale), dual-track 9:16 FG + 16:9 pure-black BG wide-canvas
  3-segment synthesis with seam-only static trim and Flow Music / official CV
  sidechain-ducked audio, full-cloud Colab GPU+CPU 3-tier packing
  (RealESRGAN_x2plus + per-segment GIMM-VFI-R-P 60fps + BiRefNet_HR-matting
  FP16 -> Standard/24fps HD/60fps UHD rowStrips), blind subagent Ear-QA voice
  packs, 60fps pacing benchmark gating, direct SSH Hangzhou publishing with
  hd_packs hardlink dedup, and Ed25519-signed immutable CAS releases (general
  LLMs follow runtime quota). Use whenever creating pets, upgrading
  matting/60fps UHD/voices, designing wide-canvas actions, or publishing packs
  and releases.
---

# Video-Driven DesktopCompanion Pet Production & Release Pipeline (v3.8.0+ SOP)

Produce studio-grade, zero-jitter, audio- and voice-synced, multi-form DesktopCompanion pets in the **single unified canonical pet-pack format** (`spriteVersionNumber: 4`, validated against `schemas/pet-pack.schema.json` and `docs/pet-pack-format.md`), with **full-cloud Colab GPU+CPU 3-tier packing (`轻享 standard` / `原画 hd 24fps` / `母带 uhd 60fps`)**, **blind multi-batch Ear-QA voice packs**, **direct passwordless SSH Hangzhou publishing (`hz-companion`)**, **Ed25519 offline-signed immutable CAS updates**, and strict user approval gates (including mandatory **1-on-1 per-action alignment** for wide-canvas `addon-packs`).

> **General LLM Policy (No Hardcoded General Models)**: Never pin specific general reasoning/coding/chat LLMs in this workflow — always follow the host's active model selection based on current quota. Only **specialized production media/vision models** are explicitly specified (`GPT-Image 2.6` / `gpt-image-2.6-sunburst` for keyframes, Google Flow `Omni 1.2 Flash` for first/last-frame locked 4K videos, `RealESRGAN_x2plus` for AI-SR, `GIMM-VFI-R-P` for 60fps VFI, and `BiRefNet_HR-matting` 2048×1152 FP16 for alpha matting).

---

## Scope, Architecture & Safety Rules

- **Single Canonical Format (`v4`)**: Legacy v2/v3 formats are permanently retired. Every pet pack directory `<pet_id>/` contains `pet.json`, WebP atlas(es) (single `spritesheet.webp` or multi-atlas / `rowStrips` per-row WebP strips), optional `audio_<action>.wav`, optional `music.json`, and **mandatory** `voice.json` + `voice_*.wav`.
- **Decoupled 3-Tier Cloud Architecture (`v3.8.0+`)**:
  - The Windows installer (`~24.7 MiB`) bundles **only `shiyi`**.
  - Cloud official pets (`nangongwan`, `songyu`, `ziling`, `nangongwan3d`, and future characters) keep their canonical standard source in `src/shiyi_desktop_pet/resources/pets/<pet_id>/` (excluded from wheel/PyInstaller in `pyproject.toml`) for regression tests, and are distributed via **Hangzhou Cloud PetStore** (`http://47.98.123.93:47635`) in up to **3 tiers**:
    1. **轻享 (`standard`, `pixelRatio: 1.0`)**: ~11–12 FPS lightweight WebP (`296×382` or `384×496`, `~23–130 MiB`), derivable directly from verified 24fps HD via `tools/build_standard_from_hd.py`.
    2. **原画 (`hd`, `pixelRatio: 1.5–2.0`, 24 FPS `rowStrips`)**: `576×744` or `592×764`, `42 ms` cadence, per-row WebP strips (`~163–246 MiB`, cold-switch first-frame decode `< 40 ms`).
    3. **母带 (`uhd`, `pixelRatio: 3.0–4.0`, 60 FPS `rowStrips`)**: `1152×1488` or `1184×1528`, `17 ms` cadence (`RealESRGAN_x2plus` + `GIMM-VFI-R-P` + `BiRefNet_HR-matting`), per-row WebP strips (`~797 MiB – 1.1 GiB`), installed to `%APPDATA%\DesktopCompanion\uhd-packs\<pet_id>\` and enabled via `uhd_pack_pets` in `settings.ini`.
- **Real `v3.8.2+` Runtime Pack Limits & Zero-Degradation Policy** (verified in `src/shiyi_desktop_pet/_pet_pack_files.py`):
  - Up to **`512` named atlases**, **`8 GiB` (`8192 MiB`)** total merged encoded atlas bytes (accommodating UHD base + UHD wide-canvas `addon-packs` at full quality), **`256 MiB`** per single encoded atlas/strip file, **`48,000,000,000 px` (48B px)** total decoded pixels, **`256,000,000 px` (256M px)** per atlas, **`16,383 px`** max side, **`1 MiB`** `pet.json`, and **`8 MiB`** per `audio`/`voice` WAV. Server `COMPANION_MAX_UPLOAD_MB` defaults to `8192` for add-ons (with v2 client/server 8 GiB capability + legacy 2,560 MiB feed compatibility).
  - **NEVER downgrade approved UHD/wide atlas quality** to work around software lag — optimize or verify the DesktopCompanion streaming pipeline (`tools/benchmark_wide_pacing.py`) instead.
- **Directory & ID Lock**: Isolate every character build inside `work/pet-runs/<pet_id>/`. Keep `pet_id` (`[a-z][A-Za-z0-9]{0,63}`) identical to the package-root folder name (`out/<pet_id>/`).
- **Don't Hog the User's Local PC**: Heavy GPU matting, AI-SR, 60fps VFI, AND heavy CPU WebP/ZIP packaging for HD/UHD tiers MUST run end-to-end on **Google Colab** (L4/A100/G4 + Google Drive `DesktopCompanion_UHD/`) unless the user explicitly asks to run locally. Always **disconnect & delete the Colab runtime** immediately once final ZIPs are SHA-256 verified and downloaded.
- **Zero Unauthorized Side Effects**: **Never** install into `%APPDATA%\DesktopCompanion\`, overwrite `src/shiyi_desktop_pet/resources/pets/`, upload to Hangzhou server, rebuild installers, commit, or push unless explicitly authorized by the user. Never launch visible GUI `DesktopCompanion.exe` windows from agent shell (use `--self-test` only; deliver previews via isolated `preview_pets/` + `.bat` launcher or playable HTML review gallery).
- **Mandatory Primary Brain Visual & Blind Ear-QA**:
  - Primary Brain MUST directly inspect via `read_file`: (a) standing/form master(s) vs 4K official refs, (b) **1:1 native-pixel face & ornament crops** vs `refs_4k/ref_front_face.png`, (c) every action's contact sheets on **BOTH pure white (`#FFFFFF`) and dark (`#11151F`) desktops**, (d) 60fps VFI motion strips for UHD builds, and (e) real Qt `AnimationCatalog.validate_atlases()`.
  - Voice packs with many clips MUST be audited via **blind `research` subagents in batches of ~15–20 clips** to prevent main-context audio bloat/compaction while still achieving 100% ear-QA coverage.

---

## Stage 0 · Pre-Production Character Research & Choreography Dossier (**Gate #1**)

Long-running linear stories (e.g., 《凡人修仙传》) evolve character faces, outfits, CGI models, and signature props across arcs. **Never skip first-hand research or mix eras.**

1. Scaffold the isolated run directory (`character_dossier.md`, `pet_spec.yaml`, `state.json`, `refs_4k/`, `videos/`, `cache/`, `out/`):
   ```powershell
   .\.venv\Scripts\python.exe -m tools.pet_pipeline init --id <pet_id> --name "<显示名>" --interaction-key <action_key> --interaction-label "<动作名>"
   ```
2. **Exhaustive Official Canon Research + Selective High-View Fan Reference + Mandatory Voice Research**:
   - **Official Canon — Inspect ALL Appearances (No View-Count Filtering)**: Systematically review **every** official episode, official clip, and canon appearance featuring the character (regardless of view count) so no arc, costume, weapon/treasure, signature move, or classic voice line is missed.
   - **Fan Creations / Derivative Works — High-View Only**: Fan edits/compilations (strictly excluding AI-synthesized fake art/clips) may be sampled by **high view count** only to gauge audience-favorite moments; final visual design, props, and voice lines MUST strictly follow official canon.
   - **Capture On-Screen Visual Evidence (Anti-Compaction-Loop Guard)**: Save real official screenshots of every iconic gesture, signature prop, and **actual canon weapon/treasure visibly held on screen** into `refs_4k_actions/`. The `browser` subagent must ONLY collect URLs, timestamps, screenshots, and a structured file index — **never batch-`read_file` dozens of captured PNGs inside the `browser` subagent**. Primary Brain performs final visual verification in lean batches (`≤ 8` images per turn).
   - **Mandatory Character Voice Research**: Systematically collect canon spoken lines (`greeting`, daily click/chat, signature interactions/spells, special forms), logging exact episodes, timestamps, tone/emotion, and verbatim subtitles for Stage 4 extraction.
3. Complete `work/pet-runs/<pet_id>/character_dossier.md` following [Character Dossier Template](./references/character-dossier-template.md):
   - **Linear Growth & Era Lock**: Map all official appearances & CGI upgrades; lock 1 canonical era/outfit (plus optional secondary forms for multi-form `forms` + `transformations`).
   - **Visual Identity Sheet (Single Source of Truth)**: Exact face/eye color, hair ornaments, layered costume, footwear, and **explicit screen-side asymmetry (`viewer's LEFT` vs `viewer's RIGHT`)**.
   - **Body Language & Anti-OOC Guard**: Neutral stance, hand habit, expression tone, and forbidden out-of-character gestures.
   - **Forms, Sequences & Character-Driven Action Roster (Canon-First, Fusion UI Ready)**:
     - Concise single-line Chinese `forms.<key>.label` (3–8 chars, fits popover pill without wrapping).
     - Design the action roster strictly around the character and official canon — never impose an arbitrary daily-action quota. Use `autoplayGroup: "spell"` + cooldowns to keep intense spells unobtrusive during work while launchable on demand.
     - Separate **persistent forms** (`transformations`: `enterAction` → `residentActions` → `exitAction`) from **one-shot performances** (`sequences`) and optional **wide-canvas addon spells** (`addon-packs`, which have their own strict 1-on-1 gate below).
     - Plan action SFX sync (`idle`: `audio: false`; signature interactions / spells / summon / dismiss / burst: `audio: true`).
   - **Mandatory Character Voice, Action-Binding, Lip-Sync Speed & Non-Conflict Rules (`voice.json`)**:
     - **Action-bound lines** (`clip.actions`): Bind directly to their canon action/spell/prop. **NEVER allow `speakingAction` (`speak`/`*Speak`) to fight with or hijack an active action, flight, transformation, or action-bound voice playback**.
     - **General / random-pool lines** (`triggers: ["greeting", "click", "interaction"]`): Classic quotes without a single visual action stay in the random greeting/click/ambient pool.
     - **Lip-moving `speakingAction` (`speakingOnly: true`) — Natural 1.0× Speech Cadence**: Match `sum(frameDurations)` to ~1.0× of the raw Flow video (~7.8–7.9s, e.g. ~188f @ 42ms in 24fps HD) — NEVER time-compress an 8s speaking clip into ~3s.
     - **Built-in & Form-Scoped Background Music (`music_catalog.json` / `music.json`)**: Encode bundled/cloud music as **48 kHz stereo AAC-LC `.m4a` (`-b:a 128k -movflags +faststart`)** — NEVER `.ogg` (frozen Windows builds ship `windowsmediaplugin.dll` WMF without FFmpeg DLLs). Set `audio: false` on musical-form short action loops so short clip audio never clashes with full tracks.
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
   - **Hard Face-Likeness & Sharpness Gate**: Always inspect a **1:1 zoomed face + ornament crop** side-by-side against `refs_4k/ref_front_face.png`. If facial bone structure, eye color, hair ornaments, or outfit details drift or look soft/painterly, **re-roll immediately** — never carry a mediocre master into Flow.
2. **User Approval Gate #2**: Present Pose A (plus any secondary form masters) side-by-side against `refs_4k/*.png` and get user approval before spending Google Flow credits.
3. Seamlessly pad Pose A to `1080×1920` (edge-pixel clamping) and stage a copy in `%TEMP%` for `chrome-devtools`:
   ```powershell
   .\.venv\Scripts\python.exe -m tools.pet_pipeline pad-9x16 `
     --input work/pet-runs/<pet_id>/<pet_id>-master.png `
     --output work/pet-runs/<pet_id>/<pet_id>-master-9x16.png `
     --stage-temp
   ```
4. **Additional Form / Flight Keyframes (Pose B Armed / Pose C Alternate Form / Pose F Flight)**:
   - Never ask Google Flow to invent a canon weapon or alternate outfit from text alone. Generate each keyframe from **approved Pose A + 4K official prop/outfit reference** via `gpt_image_generate` (`gpt-image-2.6-sunburst`) on the exact same matte gray background.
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

1. Upload `%TEMP%\<pet_id>-*-9x16.png` into `https://flow.google.com/` via `chrome-devtools` `upload_file` (never use the built-in `browser` subagent for Flow uploads).
2. Lock BOTH **First Frame** and **Last Frame** in `9:16` Portrait (`Omni 1.2 Flash`) for seamless loops (`A → A`, `B → B`, `F → F`) or exact form/flight bridges (`A → B`, `B → A`, `A → F`, `F → A`).
3. **Canonical Action, Flight & 遁光 Standards (Benchmarked Against `songyu`, `ziling` & `nangongwan3d`)**:
   - **Default `idle` (`A → A`)**: gentle breathing, natural blink, soft breeze billowing sleeves/skirt/hair (`audio: false`, `show_in_menu: true`).
   - **Cultivator Wind-Glide Flight (`moveRight` / `moveLeft`, `role: move`, `autoplayWeight: 19`, `mirrorOf: moveRight`)**:
     - Every non-grounded form gets its own form-specific flight triplet (`takeoff`/`move`/`land`) AND form-themed `burstRightAction`/`burstLeftAction` (`遁光`), wired via `currentFormAction`. Grounded/seated forms set `autoplayWeight: 0` on dummy `move` aliases and `showInMenu: false`.
     - **Strict Flight Physics**: ~38° diagonal glide matching standing scale (`fly_height / stand_height ≈ 0.59–0.61`); feet/shoes pointed sleekly backward together; arms calmly swept back; head/torso/limbs rock-steady (`stabilize_body_motion: true`, `head/torso Y-drift ≤ 3.5 px`) while strong headwind vigorously billows hair, sleeves, ribbons, and skirt (`12–16%` pixels moving). Reserve vertical bobbing strictly for chibi characters.
     - **Snappy Takeoff & Landing**: `takeoffRight` (`A → F`) & `landRight` (`F → A`) clean and responsive (`12 frames @ 60ms ≈ 0.72s`), `show_in_menu: false`.
   - **Direct Flash-to-Light 遁光 (`burstRight` / `burstLeft`, `role: burstMove`, `repeatCount: 1`)**:
     - Pure cohesive luminous orb/comet (`F → F`, `14 frames`, `~1.17s–1.20s`, `travelStartFrame: 2`, `travelEndFrame: 10`, `travelDistanceRatio: 0.5`, `minDistance: 280`, `maxVerticalRatio: 0.1`, `fx_edge_feather: [0.12, 0.05]`, `autoplayWeight: 4`, `cooldownMs: 35000`, `audio: true`, `burstFootprintWidth: 192`). Always un-premultiply studio gray backdrop contamination on luminous frames.
   - **Non-Default Form Action Richness**: Aim for **~5 distinct canon-grounded actions** per persistent form alongside its flight & 遁光 (e.g., `nangongwan3d` 3 forms × 48 core actions, `ziling` 5 forms × 79 actions).
   - **Menu Visibility (`show_in_menu`)**: `true` for clickable interactions, default `idle`, `moveRight`/`moveLeft`, `burstRight`/`burstLeft`; `false` for internal helpers (`takeoff*`/`land*`, `enter*`/`exit*`, non-default form `idle`, `speakingOnly` loops, grounded-form dummy `move*`).
4. **Wide-Canvas / 16:9 Addon-Pack (`addon-packs`) Dual-Track Pipeline & Mandatory 1-on-1 Alignment Gate (CRITICAL!)**:
   - Follow [Wide-Canvas Dual-Track Pipeline](./references/wide-canvas-dual-track-pipeline.md) in full — **NEVER autonomously batch-generate, package, or publish wide-canvas actions without explicit per-action user alignment**.
   - **Never generate a wide-canvas character directly inside a single 16:9 Flow video** (causes blurry/off-model faces and sudden background pop-in). Always use the proven **Dual-Track 3-Segment Layered Synthesis**:
     1. **1-on-1 Concept & Canon 4K Refs**: Design each wide spell as ONE continuous 3-segment closed loop (`buildup → climax → return-to-idle`), capturing 4K official episode references first for canon spells.
     2. **Dual-Model Keyframe Competition + Mockup Gate**: Generate candidate intermediate keyframes using **BOTH GPT-Image 2.6 AND Gemini** (`FG` in `9:16` matte gray locked to `Pose A` scale/footline; `BG` in `16:9` pure `#000000` black void with zero human figures). Present 16:9 `FG+BG` mockups + 1:1 face crops for user approval BEFORE running Flow.
     3. **Dual-Track 3-Segment Flow Generation**: Generate 6 frame-locked clips (`FG`: `A→FG1`, `FG1→FG2`, `FG2→A`; `BG`: `black→BG1`, `BG1→BG2`, `BG2→black`). **Do NOT upscale to 4K yet.**
     4. **Seam-Only Static Trim + Rough Preview + Audio/CV Voice**: Trim ONLY the near-static frames at segment joins to remove seam pauses, show the rough-composite MP4 preview for user sign-off, replace abrupt BGM via **Flow Music (`flowmusic.app`)** if needed, and mix **100% official anime CV voice lines** (sidechain ducking `-5` to `-6 dB`, preserving 100% SFX/BGM, verified by blind subagent Ear-QA).
     5. **Sequential Flow 4K Upscale → Colab 3-Tier Packing (`tools/colab_wide_addon_build.py`)**: Track winning UUIDs in `upscale_4k_plan.json`, run `4K 已高清重塑` one by one, then on Colab run **per-segment 60fps `GIMM-VFI-R-P` BEFORE splicing** → native `1152×2048` `BiRefNet_HR-matting` → physically-exact black-screen unpremultiplication (`0.55s` head/tail fade) + strict **1:1 base-idle scale & footline lock** (`|ΔH|≤2.5px`, `|ΔFoot|≤2.0px`) → 3-tier `rowStrips` (`standard` 1280×720@24fps / `hd` 2560×1440@24fps / `uhd` 2560×1440@60fps).
     6. **Dual-Backdrop QA & 60fps Pacing Gate**: Audit all QA sheets on `#FFFFFF` & `#11151F`, validate all 3 tiers offscreen via `apply_addon_pack()` + `validate_atlases()`, and verify 60fps pacing via `tools/benchmark_wide_pacing.py --mode surface`. Keep `/api/v1/addon-packs` unpublished until explicit user sign-off.
5. **Max-Quality Google Flow Policy**:
   - Generate **2–4 candidate takes** for complex choreography, inspect base-take **1:1 face crops + motion cleanliness** first, and re-roll immediately on any face/hand/prop/sharpness defect.
   - **Mandatory `4K 已高清重塑`** (`2160×3840` for 9:16; `3840×2160` for 16:9, 24fps, 48kHz stereo) for every winning clip, triggered sequentially one job at a time, and stored in `work/pet-runs/<pet_id>/videos/`.

---

## Stage 4 · Full-Cloud Colab GPU+CPU 3-Tier Packing (`Standard` / `24fps HD` / `60fps UHD`) & Blind Ear-QA Voice Packs

See [Cloud Pack & Release Runbook](./references/cloud-pack-and-release-runbook.md) for full Colab, voice, and CLI details.

1. **Mandatory Character Voice Pack (`voice.json` + Clean PCM WAVs) & Action-Embedded CV Voice with Blind Subagent Ear-QA**:
   - Always use **100% official anime CV spoken audio** (extracted from official episodes and vocal-isolated into `work/voice-collection/library/<character>/clean/`) — never substitute synthetic TTS when canon CV recordings exist.
   - For iconic signature actions/spells (`audio_<action>.wav`), mix the canon CV line onto the action's SFX/BGM using smooth **sidechain ducking (`-5.0` to `-6.0 dB`)** so speech is clear while preserving 100% of background SFX/music.
   - Iconic long monologues (>15–70s) that exceed a normal action clip can be wired into `voice.json` as an **ultra-rare easter egg** (`weight: 1`, `< 8 MiB` WAV limit).
   - **Blind Multi-Batch Ear-QA**: Dispatch blind `research` subagents in batches of **15–20 clips** to audition each WAV (or temp MP3) against its verbatim subtitle — checking vocal clarity, zero BGM/SFX/other-speaker bleed, zero word truncation/tail cutoff, and accurate emotion/character match. Never dump 50+ audio files into Primary Brain's main context.
   - Record approved clips in `work/voice-collection/library/voice_catalog.json` and import via `.\.venv\Scripts\python.exe tools\import_voice_library.py <pack_dir>`. *(Cross-variant reuse: when building a high-definition variant like `nangongwan3d` alongside Q-version `nangongwan`, reuse the verified WAVs from `work/voice-collection/library/<character>/clean/`, remap `actions` in `voice.json`, and validate via `load_voice_pack()`.)*
   - All 3 tiers (`standard`, `hd`, `uhd`) MUST ship with the identical verified voice pack.
2. **24fps HD Review Build (Before Spending 60fps UHD Compute)**:
   - Configure `matting.model_name: birefnet-hr-matting` (`ZhengPeng7/BiRefNet_HR-matting`, 2048×1152 FP16) + optical FX rescue (`rescue_optical_fx`, `rescue_detached_fx`, `luminous_glow_clean`, `glow_subject_mask`) in `pet_spec.yaml` and register `STANDARD_PROFILES`, `HD_PROFILES`, and `UHD_PROFILES` in `tools/build_hd_packs.py`.
   - Prefer running both matting and WebP packing on **Colab** (`tools/colab_vfi60_build.py --tiers hd`) so the user's PC stays free. Build the playable review gallery (`tools/build_review_gallery.py` → `work/review-gallery/index.html`) for user sign-off before launching full 60fps UHD builds.
3. **Full-Cloud Colab 60fps UHD + Multi-Tier Build (`tools/colab_vfi60_build.py`)**:
   - Runs 4 serialized GPU+CPU phases on Colab L4/A100/G4 synced to Google Drive `DesktopCompanion_UHD/`:
     - **Phase 0.5**: `RealESRGAN_x2plus` (FP16 standalone RRDBNet) on any source video `< sr_min_height`.
     - **Phase 1**: `GIMM-VFI-R-P` (FP16, `ds_factor=0.5`) 24fps → 60fps continuous interpolation.
     - **Phase 2**: `BiRefNet_HR-matting` (FP16, 2048×1152) + multi-thread CPU optical FX rescue.
     - **Phase 3**: `FrameAligner` + `pack_and_verify` + `rowStrips` WebP encoding + synced 48 kHz action audio + QA sheets + final ZIP archives (`uhd`, `hd`, and optionally `standard`).
   - **Idempotent Resume / Zero Redundant Recompute Guard**: Always check existing SHA-256 / completed phase outputs on Drive/workspace BEFORE running upscale, VFI, matting, or WebP encoding — **never re-run an already-verified stage**!
   - **Fast Standard Tier Derivation**: Once `hd` (24fps) is verified, lightweight `standard` (`~11–12 FPS, 1.0×`) can be derived directly via `tools/build_standard_from_hd.py` in seconds without re-running neural matting.
   - **Mandatory Colab Teardown**: As soon as final ZIPs pass SHA-256 verification on Google Drive & local download, **disconnect and delete the Colab runtime** immediately.

---

## Stage 5 · Primary Brain Dual-Backdrop, 1:1 Crop, 60fps Strip & Runtime QA Gate

1. **Mandatory Visual QA (`read_file`)**:
   - **1:1 Native-Pixel Face & Prop Crops**: Compare directly against `refs_4k/ref_front_face.png` and approved masters (zero blur, zero likeness drift, clean 5-finger hands).
   - **Pure White (`#FFFFFF`) AND Dark (`#11151F`) Dual-Backdrop Sheets**:
     - On **white**: zero dress/silk translucency bleed, zero dark glow halo smudges.
     - On **dark**: zero trapped studio-gray pockets in hair, sleeves, ribbons, capes, or inner FX rings.
   - **60fps VFI Motion Strips** (for `uhd`): Verify smooth mid-frame interpolation with zero ghost limbs, doubled props, or broken ribbon seams.
2. **Qt, Runtime & 60fps Pacing Validation**:
   - Validate every packaged ZIP (`standard`, `hd`, `uhd`) via `_safe_extract_pet_zip` + `PetRegistry` + `AnimationCatalog.validate_atlases()` + `load_voice_pack()` (`QT_QPA_PLATFORM=offscreen`).
   - For wide-canvas `addon-packs`, additionally run `apply_addon_pack()` across all 3 tiers (checking `d_anchor == (0, 0)` and `d_body == (0.0, 0.0)`) and run `tools/benchmark_wide_pacing.py --mode surface` against the real UHD base + wide addon to confirm `≥99%` exact poses, `p95 ≤ 20 ms`, `max hold ≤ 50 ms`, zero GUI cold decodes, and zero leaked raw cache.
3. **Mandatory Zero-Install Playable Review Gallery Gate**:
   - Generate `work/review-gallery/index.html` via `tools/build_review_gallery.py` so the user can inspect every Flow video, transparent 24fps/60fps animation on white/dark/checkerboard backdrops, and audio/voice clips directly in browser **before** publishing or installing.
   - Optionally stage isolated desktop preview via `tools.pet_pipeline stage-preview` (`work/pet-runs/<pet_id>/启动<显示名>预览.bat`). Never launch visible GUI windows from agent shell.

---

## Stage 6 · Direct SSH Cloud Publishing, Ed25519 Signed CAS Release & Post-Release Cleanup (Only After Explicit User Authorization)

Follow [Cloud Pack & Release Runbook](./references/cloud-pack-and-release-runbook.md) whenever the user authorizes publishing:

1. **Sync Source Pack & Tests**:
   - Sync validated standard pack into `src/shiyi_desktop_pet/resources/pets/<pet_id>/` (keeping `pyproject.toml` exclusion intact so the installer still bundles **only `shiyi`**).
   - Run `$env:QT_QPA_PLATFORM='offscreen'; .\.venv\Scripts\python.exe -m pytest -q --ignore=tests/integration/test_frozen_smoke.py`.
2. **Publish 3-Tier Cloud Resource Packs via Direct SSH (`hz-companion`)**:
   - **NEVER stage large packs through GitHub (stalls in China) or Gitee (1 GiB quota).** Upload directly via passwordless Ed25519 SSH (`scp`/`ssh hz-companion`, `root@47.98.123.93`) into `/opt/desktop-companion-server/data/pet_store/`, write atomic manifest updates, set `desktopcompanion:desktopcompanion` ownership, and **hardlink (`ln -f`)** `data/hd_packs/<pet>-hd-*.zip` → `data/pet_store/<pet>-hd-*.zip` so `/api/v1/hd-packs` stays 100% backward-compatible with **zero duplicate disk usage**.
   - **No app update is required for asset-only updates**: v3.6.2+ / v3.8.0+ clients detect updated SHA-256 via `.pack-receipt.json` and hot-reload in-place.
3. **App Release (Only When Code/UI/Version Changes Are Authorized)**:
   - Bump version across `pyproject.toml`, `__init__.py`, `product.py`, `installer.iss`, `README.md`, `docs/新手使用指南.md`, `CHANGELOG.md`, and tests.
   - Unset `QT_QPA_PLATFORM` → PyInstaller (`DesktopCompanion.spec`) → `tests/integration/test_frozen_smoke.py` → Inno Setup (`ISCC.exe packaging\installer.iss`) → `artifacts/DesktopCompanion-X.Y.Z-setup.exe` + `SHA256SUMS.txt`.
   - Publish installer + **Ed25519 offline-signed** manifest + immutable CAS objects via `tools/publish_release.py --signing-key C:\Users\23644\.desktop-companion-keys\release-ed25519.key --key-id release-2026-01` (verifying `/api/v1/update/delta -> 410` and `/api/v1/update/objects/<sha> -> 200 immutable`).
   - Commit, tag `vX.Y.Z`, push `main` + tag to GitHub (`origin`) & Gitee (`gitee`), publish Releases on both, remove previous `v<OLD>` tag & release (single-latest policy), and verify `HTTP 200` + exact byte size across all 3 channels.
4. **Post-Release Hygiene & Mandatory Live Verification**:
   - Clean superseded local caches (`work/uhd-work/`, `work/modular-staging/`, `work/review-gallery/`, `work/pet-runs/*/cache`, duplicate `Downloads` Flow `.mp4`s, `%TEMP%\colab_upload\` project bundles) and server old backups/installers/orphan CAS objects — **preserving** raw source `videos/`, `refs_4k*`, `voice_sidecar/`, `audio_custom/`, signing keys `~/.desktop-companion-keys`, and SSH keys `~/.ssh/id_ed25519_hz`.
   - Re-verify live Hangzhou Ed25519 signature, `pet-store`, hardlinked `hd-packs`, `addon-packs`, `music-packs`, 3-channel installers, local `DesktopCompanion.exe --self-test` (`exit 0`), and clean `git status`.
