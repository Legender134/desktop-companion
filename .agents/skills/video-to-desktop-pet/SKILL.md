---
name: video-to-desktop-pet
description: >-
  End-to-end automated production pipeline for high-definition, zero-jitter,
  audio- and voice-synced, multi-form DesktopCompanion pets (v3.6.2+ decoupled
  architecture, canonical spriteVersionNumber 4 + schemas/pet-pack.schema.json)
  from exhaustive official character & voice research and 4K references using
  GPT-Image 2.6 (gpt-image-2.6-sunburst), Google Flow (Omni 1.2 Flash
  first-and-last-frame locked 4K upscale), RTX GPU BiRefNet_HR-matting
  (2048x1152 FP16), 24fps HiDPI rowStrips sharded HD packs, mandatory voice
  packs (voice.json), Hangzhou Cloud PetStore publishing with automatic
  .pack-receipt.json hot-reload updates, and 3-channel CAS delta releases
  (general LLMs are never pinned and follow runtime quota). Use whenever
  creating a new desktop pet, upgrading matting/atlases/voice packs, adding
  video-driven actions/forms or sequences, or publishing cloud packs and app
  releases.
---

# Video-Driven DesktopCompanion Pet Production & Release Pipeline (v3.6.2+ SOP)

Produce studio-grade, zero-jitter, audio- and voice-synced, multi-form DesktopCompanion pets in the **single unified canonical pet-pack format** (`spriteVersionNumber: 4`, validated against `schemas/pet-pack.schema.json` and `docs/pet-pack-format.md`), with **RTX GPU `BiRefNet_HR-matting` 2K matting**, **24 FPS + HiDPI `rowStrips` sharded HD packs**, **mandatory character voice packs**, **cloud PetStore distribution with automatic 1-click hot-reload**, and only **2 clean user approval gates** before preview delivery.

> **General LLM Policy (No Hardcoded General Models)**: Never pin specific general reasoning/coding/chat LLMs in this workflow — always follow the host's active model selection based on current quota. Only **specialized production media/vision models** are explicitly specified (`GPT-Image 2.6` / `gpt-image-2.6-sunburst` for keyframes, Google Flow `Omni 1.2 Flash` for 9:16 first/last-frame locked 4K videos, and `BiRefNet_HR-matting` 2048×1152 FP16 for alpha matting).

---

## Scope, Architecture & Safety Rules

- **Single Canonical Format (`v4`)**: Legacy v2/v3 formats are permanently retired. Every pet pack directory `<pet_id>/` contains `pet.json`, WebP atlas(es) (single `spritesheet.webp` or multi-atlas / `rowStrips` per-row WebP strips), optional `audio_<action>.wav`, and **mandatory** `voice.json` + `voice_*.wav` (character voice pack is required for every official pet).
- **Decoupled Cloud Architecture (v3.5+)**:
  - The Windows installer (`~24 MiB`) bundles **only `shiyi`**.
  - All other official pets (`nangongwan`, `songyu`, `ziling`, and future characters) live in `src/shiyi_desktop_pet/resources/pets/<pet_id>/` (excluded from wheel/PyInstaller in `pyproject.toml`) as the canonical source for unit/regression tests and Standard cloud pack generation, and are distributed via **Hangzhou Cloud PetStore** (`standard` + optional `24fps HD rowStrips`).
- **Directory & ID Lock**: Isolate every character build inside `work/pet-runs/<pet_id>/`. Keep `pet_id` (`[a-z][A-Za-z0-9]{0,63}`) identical to the package-root folder name (`out/<pet_id>/`).
- **Runtime Limits & Recommended Profiles** (verified against `src/shiyi_desktop_pet/_pet_pack_files.py` & `schemas/pet-pack.schema.json`):
  - **Real Multi-Atlas Pack Limits**: Up to **`64` named atlases** (automatically split across `main.webp`, `main2.webp`, … by `tools.pet_pipeline build` at action boundaries to stay within WebP `16,383 px` per side, `128,000,000 px` per atlas, and Qt's 256 MiB single-image allocation cap), **`1 GiB`** total encoded atlas bytes, **`4,000,000,000 px` (4B px)** total decoded pixels, **`1 MiB`** `pet.json`, and **`8 MiB`** per `audio`/`voice` WAV. Never artificially cut signature spells or multi-form actions for obsolete 50M single-atlas limits!
  - **Standard Pack (`standard`, `pixelRatio: 1.0`)**: Single or multi-atlas WebP; rich multi-form 4K packs use `296×382` (e.g. `songyu`) or `384×496` (e.g. `ziling`, 5 forms + 33 audio tracks); compact single-form packs use `420×540`.
  - **24 FPS + HiDPI Sharded HD Pack (`hd`, `pixelRatio: 1.5–2.0`, `rowStrips`)**: Multi-atlas sliced into per-row WebP strips (up to 64 atlases and up to 64 `rowStrips` per atlas, `42 ms` frame cadence, e.g. `592×764 @ 2.0×` or `576×744 @ 1.5×`). Cold-switch first-frame decode `< 40 ms` with background next-row prefetch even for 100+ MiB HD packs.
- **Zero Unauthorized Side Effects**: **Never** install into `%APPDATA%\DesktopCompanion\`, overwrite `src/shiyi_desktop_pet/resources/pets/`, upload to Hangzhou server, rebuild installers, commit, or push unless explicitly authorized by the user. Always deliver previews first via isolated `work/pet-runs/<pet_id>/preview_pets/` + double-click `.bat` launcher.
- **Mandatory Primary Brain Visual & Audio QA**: Primary Brain MUST directly inspect via `read_file`: (a) standing master(s) vs 4K official refs, (b) every action's contact sheets & 1:1 hero strip on **BOTH pure white (`#FFFFFF`) and dark (`#11151F`) desktop backdrops**, (c) extracted action SFX & voice clips, and (d) real 2× Qt UI preview renders (popover + Hub gallery) before declaring PASS.

---

## Stage 0 · Pre-Production Character Research & Choreography Dossier (**Gate #1**)

Long-running linear stories (e.g., 《凡人修仙传》) evolve character faces, outfits, CGI models, and signature props across arcs. **Never skip first-hand research or mix eras.**

1. Scaffold the isolated run directory (`character_dossier.md`, `pet_spec.yaml`, `state.json`, `refs_4k/`, `videos/`, `cache/`, `out/`):
   ```powershell
   .\.venv\Scripts\python.exe -m tools.pet_pipeline init --id <pet_id> --name "<显示名>" --interaction-key <action_key> --interaction-label "<动作名>"
   ```
2. **Exhaustive Official Canon Research + Selective High-View Fan Reference + Mandatory Voice Research**:
   - **Official Canon — Inspect ALL Appearances (No View-Count Filtering)**: Never rely on text summaries or only top-viewed clips for official material. Dispatch the `browser` subagent to systematically review **every** official episode, official clip, and canon appearance featuring the character (regardless of view count) so no arc, costume, weapon/treasure, signature move, or classic voice line is missed.
   - **Fan Creations / Derivative Works — High-View Only**: Fan edits/compilations (strictly excluding AI-synthesized fake art/clips) may be sampled by **high view count** only to understand audience-favorite moments and interaction appeal; final visual design, props, and voice lines MUST strictly follow official canon.
   - **Capture On-Screen Visual Evidence (Anti-Compaction-Loop Guard)**: Save real official screenshots of every iconic gesture, signature prop, and **actual canon weapon/treasure visibly held on screen** into `refs_4k_actions/`. Always honor the real on-screen prop. **CRITICAL**: The `browser` subagent must ONLY collect URLs, timestamps, screenshots, and a structured file index — **never batch-`read_file` dozens of captured PNGs inside the `browser` subagent** (which overflows context and causes repeated `CHECKPOINT` compaction loops). Primary Brain performs final visual verification in lean batches (`≤ 8` images per turn).
   - **Mandatory Character Voice Research**: During the full official-episode sweep, systematically collect the character's canon spoken lines (covering `greeting`, daily click/chat, signature interactions/spells, and special forms), logging exact episodes, timestamps, tone/emotion, and verbatim subtitles for Stage 4 voice extraction.
3. Complete `work/pet-runs/<pet_id>/character_dossier.md` following [Character Dossier Template](./references/character-dossier-template.md):
   - **Linear Growth & Era Lock**: Map all official appearances & CGI upgrades; lock 1 canonical era/outfit (plus optional secondary forms for multi-form `forms` + `transformations`).
   - **Visual Identity Sheet (Single Source of Truth)**: Exact face/eye color, hair ornaments, layered costume, footwear, and **explicit screen-side asymmetry (`viewer's LEFT` vs `viewer's RIGHT`)**.
   - **Body Language & Anti-OOC Guard**: Neutral stance, hand habit, expression tone, and forbidden out-of-character gestures.
   - **Forms, Sequences & Character-Driven Action Roster (Canon-First, Fusion UI Ready)**:
     - Define concise single-line Chinese `forms.<key>.label` (3–8 chars, fits popover pill without wrapping, e.g., `白凤常服态`, `紫银宝莲铃御宝态`, `大殿抚古筝态`).
     - Because multi-atlas packs support up to `64` atlases / `1 GiB` / `4B` decoded pixels, **design the action roster strictly around the character and official anime canon from Stage 0 research — never impose a rigid "must have daily actions" quota**. Some characters may be predominantly or almost entirely combat/spell/treasure actions; others naturally combine daily scenes, signature spells/treasures, and multi-form outfits. Include every canon gesture, spell, treasure, and form that belongs to the character and works cleanly as a desktop action (using `autoplayGroup: "spell"` + cooldowns to keep intense spells unobtrusive during work while launchable on demand).
     - Separate **persistent forms** (`transformations`: `enterAction` → `residentActions` → `exitAction`) from **one-shot performances** (`sequences`: e.g., `flightSortie`, `dunguangDash`, `bellFlightSortie`).
     - Plan action SFX sync (`idle`: `audio: false`; signature interactions / spells / summon / dismiss / burst: `audio: true`).
   - **Mandatory Character Voice, Action-Binding, Lip-Sync Speed & Non-Conflict Rules (`voice.json`)**:
     - Be flexible and include all iconic lines that truly belong to the character:
       - **Action-bound lines** (`clip.actions`): When a line belongs to a specific canon action/spell/prop, bind it directly to that action. **NEVER allow dedicated `speakingAction` (`speak`/`*Speak`) to fight with or hijack an active action, flight, transformation, or action-bound voice playback** (`VoiceController` + `PlaybackCoordinator` enforce `allow_speaking_action=False` for action-bound triggers and retire `speakingAction` cleanly whenever a new action/wander starts).
       - **General / random-pool lines** (`triggers: ["greeting", "click", "interaction"]`): Classic character quotes that have no single visual action stay in the random greeting/click/ambient pool, matching existing pets.
       - **Lip-moving `speakingAction` (`speakingOnly: true`) — Natural 1.0× Speech Cadence**: Leverage `forms.<id>.speakingAction` / `voice.json` `formActions` & `clip.speakingAction` with real-time WAV RMS pause gating (`voice_envelope.py`), AND **ALWAYS match `speakingAction` duration (`sum(frameDurations)`) to ~1.0× of the raw Flow video (~7.8–7.9s, e.g. `frame_count: 56, frame_ms: 140` -> ~188f @ 42ms in 24fps HD)** — NEVER time-compress an 8s speaking clip into ~3s (which causes chipmunk fast-forward lip movement!).
     - **Built-in & Form-Scoped Background Music (`music_catalog.json` / `music.json`)**: App-bundled music lives in `src/shiyi_desktop_pet/resources/music/` encoded as **48 kHz stereo AAC-LC `.m4a` (`-b:a 128k -movflags +faststart`)** — NEVER `.ogg`, because frozen Windows builds ship `windowsmediaplugin.dll` (Windows Media Foundation) without FFmpeg DLLs! For musical/instrument forms (e.g., Songyu's `guzheng`), provide a `music.json` sidecar with `"useBuiltinLibrary": true`, `"allowCustomImport": true`, and `"triggerActions": [...]` (so entering the form OR playing any instrument action guarantees picking & playing a track from the built-in + custom library), and set `audio: false` on that form's short action loops so short video audio never clashes with full songs.
     - List all researched official voice lines (episode, timestamp, verbatim text, category, action binding vs random pool) so the user approves the voice plan together with visual/action plans.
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
   - Never ask Google Flow to invent a canon weapon or alternate outfit from text alone. Generate each keyframe from **approved Pose A + 4K official prop reference** via `gpt_image_generate` (`gpt-image-2.6-sunburst`) on the exact same matte gray background.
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
3. **Canonical Action, Flight & 遁光 Standards (Benchmarked Against `songyu`, `ziling` & `nangongwan`)**:
   - **Default `idle` (`A → A`)**: gentle breathing, natural blink, soft breeze billowing sleeves/skirt/hair (`audio: false`, `show_in_menu: true`).
   - **Cultivator Wind-Glide Flight (`moveRight` / `moveLeft`, `role: move`, `autoplayWeight: 19`, `mirrorOf: moveRight`) — Ziling Gold-Standard Benchmark**:
     - Cultivators fly (`御风飞行`) — never ground-walk. Every non-grounded form MUST have its own form-specific flight triplet (`takeoff`/`move`/`land`) AND its own form-themed `burstRightAction`/`burstLeftAction` (`遁光`), wired via `currentFormAction: moveRight` / `currentFormAction: burstRight` on `sequences`. Grounded/seated special forms set `autoplayWeight: 0` on dummy `move` aliases and `showInMenu: false` so wandering automatically pauses in that form.
     - **Strict Ziling Flight Physics (Foot Angle, Hand Posture, Still Limbs / Flowing Fabric)**:
       - Sleek ~38° diagonal glide matching standing master scale (`fly_height / stand_height ≈ 0.59–0.61`).
       - **Feet/shoes**: pointed sleekly backward together along the flight axis (NO bent knees, NO dangling/kicking feet).
       - **Arms/hands**: relaxed and calmly swept back along the body sides (NO raised, spread, or flailing arms).
       - **Still limbs, living fabric**: Head, torso, arms, hands, and trailing legs MUST stay rock-steady (`stabilize_body_motion: true`, `head/torso Y-drift ≤ 3.5 px`) while strong headwind vigorously billows hair, translucent sleeves, ribbons, and skirt (`12–16%` pixels moving, `frame_count: 20, frame_ms: 90` -> ~`1.80s` smooth cruise cycle). Reserve vertical bobbing strictly for chibi characters.
     - **Snappy Standing ↔ Flight Transitions**: Keep `takeoffRight` (`A → F`, `trim_start_sec: 0.4, trim_end_sec: 4.4`) & `landRight` (`F → A`, `trim_start_sec: 0.2, trim_end_sec: 3.6`) clean and responsive (`12 frames @ 60ms ≈ 0.72s`), declare `takeoffAction` / `landAction` on `moveRight` (and `mirrorOf` left variants on `moveLeft`), and set `show_in_menu: false` on takeoff/land helpers.
   - **Direct Flash-to-Light 遁光 (`burstRight` / `burstLeft`, `role: burstMove`, `repeatCount: 1`)**:
     - Every flying form gets its own form-colored `burstRightAction` / `burstLeftAction` (`F → F`, `14 frames`, `~1.17s–1.20s`, `travelStartFrame: 2`, `travelEndFrame: 10`, `travelDistanceRatio: 0.5`, `minDistance: 280`, `maxVerticalRatio: 0.1`, `fx_edge_feather: [0.12, 0.05]`, `autoplayWeight: 4`, `cooldownMs: 35000`, `audio: true`, `burstLeft` uses `mirrorOf: burstRight`, verify `burstFootprintWidth: 192` in logical pixels so wide canvases have zero mid-screen dead zones).
     - Always un-premultiply studio gray backdrop contamination on luminous comet frames so dark and light desktops stay halo-free.
   - **Non-Default Form Action Richness**: Every persistent form (not just `default`) should aim for **~5 rich, distinct canon-grounded (or character-faithful) interactive actions** alongside its form flight & 遁光 so switching forms feels deeply rewarding (benchmarked against `ziling`'s `amethystDance` 5-action form).
   - **Sequences (`sequences`) & Multi-Form Transformations (`forms` + `transformations`)**:
     - Declare reusable scripted showcases (`sequences`) and persistent form switches (`enterAction` → `residentActions` → `exitAction`) compatible with Fusion UI's separated **形态 / 演出** sections, **`全部形态`** cross-form browsing, and **`直接切换` / `完整过渡`**.
4. **Menu Visibility Discipline (`show_in_menu`)**:
   - `true`: real player-clickable interactions, default `idle`, wandering `moveRight`/`moveLeft`, `burstRight`/`burstLeft`.
   - `false`: internal helpers (`takeoff*`/`land*`, `flightCruise*`, `enter*`/`exit*`, non-default form `idle`, grounded-form dummy `move*`).
5. **Max-Quality Google Flow Policy**:
   - Prioritize maximum visual fidelity over credit savings; generate **2–4 candidate takes** for complex choreography and cherry-pick the cleanest take (re-roll immediately on face/hand/prop defects).
   - **Mandatory `4K 已高清重塑`** (`2160×3840`, 24fps, 48kHz stereo) for every winning clip, triggered sequentially one job at a time, and stored in `work/pet-runs/<pet_id>/videos/`.

---

## Stage 4 · `BiRefNet_HR-matting` 2K GPU Matting, Zero-Jitter Alignment, Audio/Voice Sync & Dual-Tier Packing

See [Cloud Pack & Release Runbook](./references/cloud-pack-and-release-runbook.md) for full setup and CLI details.

1. **Configure `pet_spec.yaml` Matting Backend**:
   - Set `matting.model_name: birefnet-hr-matting` (uses `ZhengPeng7/BiRefNet_HR-matting` 2048×1152 FP16 via `_birefnet_gpu_worker.py` in `C:\Users\23644\.venvs\pet-matting-gpu`, eliminating white-dress translucency, hair/cape gray pockets, and skirt holes). Only fall back to `isnet-anime` if no CUDA GPU is available.
   - Enable `rescue_optical_fx: true` (plus `rescue_detached_fx` / `luminous_glow_clean` / `glow_subject_mask` where needed) for floating props, spell rings, lightning, petals, and 遁光 trails.
2. **Build Standard Pack (`tools.pet_pipeline build`)**:
   ```powershell
   .\.venv\Scripts\python.exe -m tools.pet_pipeline build --spec work/pet-runs/<pet_id>/pet_spec.yaml
   ```
   - Extracts frames with SHA-256 cache & `loop_close`, runs `BiRefNet_HR-matting` + optical FX rescue + corner despill + 4-corner alpha zeroing, computes ONE global union-envelope alignment (`fixed_camera`, boot-ROI drift `≤ 1.5 px`), syncs Flow stereo audio (`atempo` matching exact `sum(frame_durations)`, `-16 LUFS`, `40ms/80ms` fades, target `5.2s–6.5s` for `~7.92s` Flow clips), and validates JSON Schema + Pillow + Qt WebP.
3. **Mandatory Character Voice Pack (`voice.json` + Clean PCM WAVs)**:
   - Extract the researched official canon voice segments, run vocal isolation / BGM cleanup, complete ear-QA approval (`passed_round1` / `passed_round2`) in `work/voice-collection/library/voice_catalog.json`, and import into the pet pack via `.\.venv\Scripts\python.exe tools\import_voice_library.py <pack_dir>`. Both Standard and 24fps HD packs MUST ship with the verified voice pack.
   - *Cross-Variant Voice Reuse*: When building a separate high-definition variant for an existing character (e.g., keeping Q-version `nangongwan` untouched while creating `nangongwan3d`), note that `tools/import_voice_library.py` filters `voice_catalog.json` by `clip.pet_id == definition.pet_id` by default — reuse the already Ear-QA-passed clean WAVs from `work/voice-collection/library/<character>/clean/` and remap `actions` in `voice.json` to the new pet's action keys (still validating via `load_voice_pack()`).
4. **Optional 24 FPS + HiDPI `rowStrips` Sharded HD Pack**:
   - Register the pet in `HD_PROFILES` (`tools/build_hd_packs.py`) and run `.\.venv\Scripts\python.exe tools\build_hd_packs.py <pet_id>` to generate 24 FPS per-row WebP strips + `artifacts/hd-packs/<pet_id>-hd-v2.0.0.zip` (with `voice.json` + WAVs bundled automatically).

---

## Stage 5 · Primary Brain Dual-Backdrop Visual, Audio & Runtime QA Gate

1. Stage the isolated preview, verify live `PetRegistry` → `AnimationCatalog` + `PetPreviewStore` admission, export 1:1 hero strip, and create the double-click `.bat` launcher:
   ```powershell
   .\.venv\Scripts\python.exe -m tools.pet_pipeline stage-preview --spec work/pet-runs/<pet_id>/pet_spec.yaml
   ```
2. **Mandatory Dual-Backdrop Visual Inspection (`read_file`)**:
   - Inspect contact sheets and representative keyframes on **BOTH pure white (`#FFFFFF`) AND dark (`#11151F`) desktops**:
     - On **white**: zero dress/silk translucency bleed, zero dark glow contrast smudges.
     - On **dark**: zero trapped gray studio pockets in hair, sleeves, ribbons, capes, or inner FX rings.
     - On **both**: exact face likeness vs `character_dossier.md`, clean 5-finger hands, intact floating props/FX, zero clipping, crisp 1:1 desktop edges (`out/qa/hero_strip_1to1.png`).
3. **Mandatory Audio & Voice Pack Audit (`read_file`)**:
   - Audit every action SFX WAV and **every** imported character voice clip in `voice.json` (convert to temp MP3 if needed) via `read_file` to verify clean vocal isolation (zero BGM/noise bleed), full playback without truncation/pops, exact subtitle-to-audio match, and accurate action/greeting trigger bindings.
4. **MANDATORY Zero-Install Playable Video & 24fps Animation Review Gallery Gate (Before 60fps UHD / Install)**:
   - **After Primary Brain audits every Flow video AND packs the 24fps HD build**, ALWAYS generate the standalone `file:///`-compatible playable HTML review gallery via `tools/build_review_gallery.py` (`work/review-gallery/index.html`) so the user can watch **every single audited Flow video AND every transparent 24fps matted animation** (on pure white, dark, and checkerboard backdrops, plus audio/music previews) directly in the browser **without installing anything**.
   - **STOP and present this playable review gallery for user inspection BEFORE spending heavy 60fps Colab VFI compute, rebuilding installers, or publishing.** Keep the Colab GPU session alive during review if requested.
   - Present dual-backdrop QA comparisons and hand off `work/pet-runs/<pet_id>/启动<显示名>预览.bat` when desktop preview is also requested. Never launch visible GUI windows directly from agent shell.

---

## Stage 6 · Cloud Publishing & Optional 3-Channel App Release (Only After Explicit User Authorization)

Follow [Cloud Pack & Release Runbook](./references/cloud-pack-and-release-runbook.md) whenever the user authorizes publishing:

1. **Sync Source Pack & Tests**:
   - Copy validated standard pack into `src/shiyi_desktop_pet/resources/pets/<pet_id>/` (keeping `pyproject.toml` exclusion intact so the installer still bundles **only `shiyi`**).
   - Run `$env:QT_QPA_PLATFORM='offscreen'; .\.venv\Scripts\python.exe -m pytest -q --ignore=tests/integration/test_frozen_smoke.py`.
2. **Publish Cloud Resource Packs (Standard + 24fps HD)**:
   - Build & upload Standard pack + preview via `tools/build_pet_store_packs.py --pets <pet_id> --upload`, and publish `artifacts/hd-packs/<pet_id>-hd-v2.0.0.zip` to Hangzhou server (`47.98.123.93:47635`).
   - Verify `/api/v1/pet-store` and `/api/v1/hd-packs` serve the exact SHA-256 and byte sizes.
   - **No app update is required for asset-only updates**: v3.6.2+ clients automatically detect the new SHA-256 via `.pack-receipt.json` and offer 1-click in-place hot-reload inside「灵伴馆」and「更新与反馈」.
3. **App Release (Only When Code/UI/Version Changes Are Authorized)**:
   - Bump version across `pyproject.toml`, `__init__.py`, `product.py`, `installer.iss`, `README.md`, `docs/新手使用指南.md`, `CHANGELOG.md`, and test assertions.
   - Unset `QT_QPA_PLATFORM` → PyInstaller (`DesktopCompanion.spec`) → `tests/integration/test_frozen_smoke.py` → Inno Setup (`ISCC.exe packaging\installer.iss`) → `artifacts/DesktopCompanion-X.Y.Z-setup.exe` + `SHA256SUMS.txt`.
   - Publish installer + file-level CAS delta objects to Hangzhou server via `tools/publish_release.py`.
   - Commit, tag `vX.Y.Z`, push `main` + tag to GitHub (`origin`) & Gitee (`gitee`), publish Releases on both, remove previous `v<OLD>` tag & release (single-latest policy), and verify `HTTP 200` + exact byte size across all 3 channels.
