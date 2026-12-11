# Wide-Canvas 16:9 Addon-Pack Dual-Track Production Pipeline

Battle-tested workflow established during the `nangongwan3d` 6-spell wide-canvas (`addonId: "wide-spells"`) production. Solves the two classic failure modes of 16:9 desktop-pet spells — **blurry/off-model faces** and **jarring background pop-in / seam stalls** — while preserving **exact 1:1 scale lock** to the base pet's standing idle pose at full `2560×1440` 60fps UHD quality.

> **Hard Quality Rule**: NEVER downgrade or re-encode an approved `2560×1440` 60fps UHD wide addon pack to chase playback FPS. DesktopCompanion v3.8.2+ streams 6-cell `15360×1440` `rowStrips` at 60fps natively (5-worker parallel decode, 4-row atomic opening prebuffer, 6-row rolling horizon, transient `cache_raw=False`, Win32 atomic `UpdateLayeredWindow` geometry+frame swap, up to `8,192 MiB` merged atlas budget / `256 MiB` single-file cap).

---

## Why Dual-Track Layered Synthesis Beats Single-Track 16:9

- **Single-track 16:9 fails**: When a character is generated directly inside a 16:9 wide frame, the character occupies only ~25–30% of the canvas width/height. Even at 4K, facial details blur/drift, hands deform, and background VFX either clip abruptly or trap gray/black boxes on transparent desktops.
- **Dual-track solution**:
  1. **Foreground Track (`FG`, `9:16` Portrait, solid matte gray `#9B9EA6`–`#A5A8B0`)**: Character fills the full portrait frame with native 1:1 face sharpness identical to the base pet; exact start & end frame locked to the approved standing form master (`Pose A`).
  2. **Background Track (`BG`, `16:9` Landscape, pure `#000000` black void, ZERO human figures)**: Pure cinematic spell/environment VFX starting and ending on pure black (`BG0_black`) so effects emerge and dissipate naturally without popping in or out.

---

## Stage W0 · 1-on-1 Choreography Alignment & 4K Canon Reference Capture

1. **One Continuous Multi-Segment Action**: A signature wide spell (e.g., 《轮回神光》) is **one continuous action** composed of **3 closed-loop segments** (`buildup → climax → return-to-idle`), NOT split into separate menu actions.
2. **Canon 4K Source Capture**:
   - For canon anime spells, capture high-resolution 4K screenshots of the exact signature poses & VFX moments from official episodes (using the built-in `browser` subagent with logged-in member account, zoomed/fullscreen) into `work/pet-runs/<pet_id>/wide_v2/canon_4k_refs/`.
   - For purely original wide actions, skip canon capture.
3. **1-on-1 Alignment Gate**: Align each action's canon concept, owning form, segment beats, and visual climax with the user **before** generating keyframes or spending Google Flow credits.

---

## Stage W1 · Dual-Model Keyframe Competition & 16:9 Mockup Approval Gate

1. **Double Keyframe Pool (GPT-Image 2.6 + Gemini)**:
   - Generate candidate intermediate keyframes using **BOTH** `gpt_image_generate` (`gpt-image-2.6-sunburst`) **AND** `image-generator` (Gemini) to double candidate quality and pick the strongest likeness + visual impact.
   - **Never skip 1:1 face-crop auditing** against `refs_4k/ref_front_face.png` and `Pose A`. Re-roll immediately on any likeness drift, wrong outfit/ornament, or painterly softness.
2. **FG Keyframes (`FG1`, `FG2`, `9:16` `1080×1920`, matte neutral gray)**:
   - Use the approved standing form master (`Pose A`, `1080×1920`) as **both** the start and end anchor.
   - Align `FG1` and `FG2` footline, height, and horizontal center onto `Pose A` (`align-keyframe`) so there is zero scale drift across segments.
3. **BG Keyframes (`BG1`, `BG2`, `16:9` `2560×1440` / `1920×1080`, pure `#000000` black void)**:
   - Generate high-impact pure VFX / domain / environment plates on pure black (`#000000`) with **zero character silhouette** and **no rectangular edge clipping** (outer edges fade smoothly to pure black so desktop edges stay seamless).
   - Prepare a pure `#000000` `BG0_black` start/end frame.
4. **Mandatory User Mockup Gate**:
   - Composite quick 16:9 preview mockups (`Pose A → FG1+BG1 → FG2+BG2 → Pose A`) and present them in a Markdown artifact (`RequestFeedback: true`).
   - **NEVER proceed to Google Flow until the user approves the keyframes!**

---

## Stage W2 · Google Flow Dual-Track 3-Segment First/Last-Frame Lock

For each approved wide action, generate **6 frame-locked clips** in Google Flow (`Omni 1.2 Flash`, `chrome-devtools` MCP uploading staged frames from `%TEMP%`):

| Track | Aspect | Segments (First → Last Frame) | Notes |
|---|---|---|---|
| **FG (Character)** | `9:16` Portrait | `seg1: Pose A → FG1`<br>`seg2: FG1 → FG2`<br>`seg3: FG2 → Pose A` | 2–3 takes/segment; cherry-pick sharpest face, stable 5-finger hands, and smooth body motion. |
| **BG (Spell VFX)** | `16:9` Landscape | `seg1: BG0_black → BG1`<br>`seg2: BG1 → BG2`<br>`seg3: BG2 → BG0_black` | Pure black start & end guarantees organic bloom-in and fade-out with zero abrupt pop-in. |

- **CRITICAL COST/TIME RULE**: **Do NOT run `4K 已高清重塑` or 60fps VFI yet!** Download and inspect base takes first until the user signs off on the rough-composite motion.

---

## Stage W3 · Seam-Only Static Trim, Rough Preview & Official CV Audio Mastering

1. **Seam-Only Static-Frame Trimming (Eliminates Segment-Join Stutter)**:
   - Flow frame-locked clips naturally ease to near-zero velocity at their start and end frames. Joining untrimmed segments causes visible pauses at `seg1|seg2` and `seg2|seg3`.
   - Measure per-frame optical/pixel delta near each join and **trim ONLY the near-static head/tail padding** at segment seams (`seg1` tail, `seg2` head & tail, `seg3` head).
   - **Never** aggressively drop interior motion frames or run heavy temporal blending that degrades motion clarity — clean seam trims alone remove the pause.
2. **Rough-Composite Preview Gate (Zero-Cost User Review)**:
   - Composite the trimmed base-resolution `FG + BG` into a single playable MP4 per action + an HTML review page (`work/pet-runs/<pet_id>/wide_v2/review_*.html`) so the user can directly inspect pacing, seam smoothness, and visual impact.
   - Iterate or drop weak actions here before spending 4K upscale credits or Colab GPU hours.
3. **Cohesive BGM & 100% Official CV Voice Mastering**:
   - Preserve native Flow spell SFX/ambience whenever cohesive. If segment joins cause an abrupt BGM shift (e.g., musical/rainy spells), generate ONE continuous full-length atmospheric BGM track in **Flow Music (`flowmusic.app`, free unlimited — NEVER burn Flow video credits)** matched to the action's duration and mood.
   - For iconic canon spells, layer **100% official anime CV spoken lines** (extracted from official episodes, vocal-isolated, NEVER synthetic TTS!) on top of the spell SFX/BGM using smooth **sidechain ducking (`-5.0` to `-6.0 dB`)** so speech is crystal-clear while 100% of spell SFX/music survives.
   - Validate every isolated voice clip and final mixed action WAV via **blind `research` subagent Ear-QA** (zero other-speaker bleed, zero clipped final syllables, clean 40ms tail fade, `< 8 MiB` WAV cap, 48 kHz stereo PCM).
   - Iconic long monologues (>15–70s) that outlast a short action should be added to the base pet's `voice.json` as an **ultra-rare easter egg** (`weight: 1`, `< 8 MiB` WAV).

---

## Stage W4 · Sequential Flow 4K Upscale & Full-Cloud Colab 3-Tier Packing

1. **Record & Trigger Sequential `4K 已高清重塑`**:
   - Save every winning action's Flow `project_id` and 6 clip `uuid`s in `work/pet-runs/<pet_id>/wide_v2/upscale_4k_plan.json`.
   - Trigger **`4K 已高清重塑` strictly one job at a time** (FG → `2160×3840`, BG → `3840×2160`, 24fps, 48kHz stereo).
2. **Full-Cloud Colab L4/A100 Build (`tools/colab_wide_addon_build.py`)**:
   - Run all heavy GPU & CPU work on Colab synced to Google Drive (keeping the user's PC free), in 3 serialized phases:
     - **Phase 1 — Per-Segment 60fps VFI BEFORE Splicing**: Run `GIMM-VFI-R-P` (FP16, `ds_factor=0.5`) 24→60fps on each trimmed segment *individually* BEFORE concatenating segments (prevents cross-seam optical-flow artifacts!).
     - **Phase 2 — Native Portrait Matting**: Run `BiRefNet_HR-matting` (FP16, native `1152×2048` portrait) on deduplicated FG frames.
     - **Phase 3 — Physically-Exact Unpremultiplied Composite + 1:1 Base Idle Scale Lock + 3-Tier Packing**:
       - Extract true straight-alpha RGBA from pure-black BG frames using physically-exact black-screen unpremultiplication + `0.55s` spotless head/tail alpha fade (zero dark halos on white desktops, zero black-box edges).
       - Lock FG character height (`|ΔH| ≤ 2.5 px`) and footline (`|ΔFoot| ≤ 2.0 px`) strictly **1:1** to the installed base pet's idle pose (`UHD_CHAR_H`, `UHD_Y_FEET`, `UHD_CX`, bottom-center anchor `(1280, 1440)` at `2.0×` / `(640, 720)` at `1.0×`).
       - Pack all 3 distribution tiers as streaming `rowStrips` (6 cells/strip = `15360×1440` WebP):
         - `standard`: `1280×720`, `24fps`, `pixelRatio: 1.0`
         - `hd`: `2560×1440`, `24fps`, `pixelRatio: 2.0`
         - `uhd`: `2560×1440`, `60fps`, `pixelRatio: 2.0`
       - Generate dual-backdrop QA sheets (`#FFFFFF` + `#11151F`), 1:1 face crops, seam strips, 60fps VFI strips, and SHA-256 verified distribution ZIPs.
   - **Disconnect & delete the Colab runtime immediately** once final ZIPs are SHA-256 verified and downloaded locally.

---

## Stage W5 · Visual QA, Qt Contract & 60fps Pacing Gate

1. **Primary Brain Visual Inspection (`read_file`)**:
   - Inspect every action's QA sheets on **BOTH `#FFFFFF` white AND `#11151F` dark** desktops (verify zero dark halos on white, zero trapped gray pockets on dark, clean head/tail fade, 1:1 face likeness, clean seams, and smooth 60fps VFI strips).
   - Build a local playable HTML acceptance gallery (`acceptance_gallery.html` + voice audition page) for explicit user sign-off before local installation or Hangzhou server publishing.
2. **Isolated Offscreen Qt Validation**:
   - Verify all 3 tiers (`standard`, `hd`, `uhd`) via `apply_addon_pack()` + `AnimationCatalog.validate_atlases()` (`QT_QPA_PLATFORM=offscreen`) and verify 1:1 foot/anchor stability (`d_anchor == (0, 0)`, `d_body == (0.0, 0.0)`).
3. **60fps Frame-Pacing Gate (`tools/benchmark_wide_pacing.py`)**:
   ```powershell
   .\.venv\Scripts\python.exe -B tools\benchmark_wide_pacing.py `
     --mode surface `
     --base "$env:APPDATA\DesktopCompanion\uhd-packs\<pet_id>" `
     --addon "$env:APPDATA\DesktopCompanion\addon-packs\<pet_id>\<addon_id>"
   ```
   Confirm `≥99%` exact authored poses per spell/DPI (`100% / 175% / 200%`), `p95 ≤ 20 ms`, `p99 ≤ 33.4 ms`, `max hold ≤ 50 ms`, `selector p99 < 2 ms`, zero GUI-thread cold WebP decodes, zero transient raw LRU insertions, and 0-byte leak across drain cycles.
4. **Wide-Canvas Runtime Contracts (Already Built into DesktopCompanion v3.8.2+)**:
   - Wide single-layer interactions automatically derive their canonical actor footprint from the owning form's idle body rect anchored at the shared foot (preventing saved-position drift, edge-clamp foot jumps, bubble drift, and outer-VFX click capture — with optional explicit `interactionRect` supported in `schemas/pet-pack.schema.json`).
   - Size-changing window transitions (`384×496 ↔ 1280×720`) use atomic Win32 `UpdateLayeredWindow` before `setGeometry()` so DWM never flashes the previous bitmap shifted to the left/right.
