# Prompt Templates for Video-Driven Desktop Pets

Copy and fill `<PLACEHOLDERS>` from the character's 4K daylight official references (`refs_4k/`).

---

## 1. GPT-Image 2.6 · Donghua-Exact Standing Master (`gpt-image-2.6-sunburst`)

Pass `refs_4k/ref_front_face.png` and `refs_4k/ref_fullbody.png` as reference images (`size="1024x1536"`).

```text
High-end 3D Chinese donghua CG character full-body standing render of <CHARACTER_NAME>, matching the attached official 4K episode screenshots with 100% likeness and rendering fidelity.

[Identity & Style Lock]
- Preserve the EXACT 3D CG rendering style, PBR silk/skin shading, facial bone structure, eye color (<EYE_COLOR>), eyebrow shape, lip color, hairstyle (<HAIRSTYLE>), hair ornaments (<HEADPIECE_DETAILS>), and jewelry (<NECKLACE_EARRINGS>) from the attached front-face reference. Do NOT stylize into 2D anime or alter facial proportions.
- Strictly preserve the exact outfit from head to toe as shown in the full-body reference: <OUTFIT_TOP>, <SLEEVES>, <WAIST_SASH_AND_ASYMMETRIC_ORNAMENTS_BY_VIEWER_LEFT_RIGHT>, <SKIRT_OR_ROBE>, <FOOTWEAR>.

[Pose & Framing]
- Upright, serene full-body front-facing neutral standing pose, looking straight toward the camera with a gentle calm expression.
- Feet planted naturally together/slightly apart, completely visible down to the soles of her/his <FOOTWEAR>.
- Hands resting relaxed in neutral idle posture (<HAND_IDLE_POSE>, e.g. lightly clasped in front of lower waist / resting naturally at sides) with natural five-finger anatomy.
- Full body centered with generous empty margin above head, below shoes, and on both sides (character height ~78% of frame height).

[Background & Lighting]
- Completely flat, uniform, unlit solid matte neutral medium gray background (#9EA1A8).
- ZERO floor shadow, ZERO cast shadow, ZERO vignette, ZERO gradient, ZERO mist, ZERO particles, ZERO props or furniture.
- Clean soft neutral studio daylight matching the daylight reference screenshots.
```

---

## 2. Google Flow (Omni 1.2 Flash) · Static-Camera `idle` Loop (8s, First+Last Frame Locked)

```text
High-end 3D Chinese xianxia donghua CG character idle loop animation (8 seconds).
[Camera & Background Lock] Static locked-off tripod camera, zero camera movement, zero zoom, zero pan. Completely flat uniform unlit solid matte neutral gray background with zero lighting shifts, zero floor shadows, zero particles.
[Body Anchor Lock] <CHARACTER_SHORT_DESC> stands upright and serenely in place with both <FOOTWEAR> planted completely motionless on the exact same spot, hands resting <HAND_IDLE_POSE>.
[Detailed Gentle Breeze & Life Motion] Very subtle calm breathing in shoulders and chest, one gentle natural blink of her/his <EYE_COLOR> eyes, and a soft gentle breeze gracefully billowing <FLOWING_SLEEVES_SKIRT_HAIR> before smoothly settling back to rest by 8.0s. Keep all motion graceful and contained inside the frame.
[Style & Identity Guard] Strictly preserve the exact 3D Chinese donghua CG rendering style, PBR silk/skin luminescence, exact face likeness, <KEY_ACCESSORIES_LEFT_RIGHT>, zero motion blur, seamlessly returning to the exact starting and ending pose.
```

---

## 3. Google Flow (Omni 1.2 Flash) · Precision Hand-Guided Object Lifecycle `interaction` (8s, First+Last Frame Locked)

Use this structure whenever a prop (teacup, sword, lantern, scroll, talisman, spirit beast) appears and disappears:

```text
High-end 3D Chinese xianxia donghua CG character full-body action loop animation (8 seconds).
[Camera & Background Lock] Static locked-off tripod camera, zero camera movement, zero zoom, zero pan. Completely flat uniform unlit solid matte neutral gray background throughout with zero lighting shifts, zero floor shadows, zero furniture.
[Body & Spatial Anchor Lock] <CHARACTER_SHORT_DESC> stands upright with both <FOOTWEAR> planted completely motionless on the exact same spot throughout. <ASYMMETRIC_SOURCE_ANCHOR, e.g. Her small dark-green jade storage pouch is located ONLY on the viewer's RIGHT side of her waist sash; never spawn a second pouch on the viewer's left side.>
[Precision Hand-Guided Object Lifecycle (0.0s to 8.0s)]
- 0.0s to 1.0s (Initiate From Anchor): From her/his neutral idle pose, <WHICH_HAND> reaches directly to <SOURCE_ANCHOR>. A small, tight, crisp <GLOW_COLOR> spark glows directly at the anchor point.
- 1.0s to 2.5s (Palm-Guided Summon): <WHICH_HAND> lifts that compact glowing spark smoothly to chest height into cupped hands; right inside the hands, the compact light smoothly condenses into <PROP_DESCRIPTION> held cleanly with natural five-finger grip (no wild sweeping energy ribbons across the legs or skirt).
- 2.5s to 4.8s (Hero Action): <HERO_ACTION_DESCRIPTION — e.g. raises celadon teacup near lips, tilts head slightly, gently closes eyes, softly blows so a thin curl of white tea steam rises and vanishes cleanly above the rim>.
- 4.8s to 5.7s (In-Palm Sealing): <RECOVERY_GESTURE — lowers prop to chest height, free hand sweeps gracefully over the prop in a refined storing gesture>.
- 5.7s to 6.7s (Hand-Guided Return): Directly inside her/his hands at chest level, <PROP> cleanly shrinks and condenses in place into a single tiny, compact glowing <GLOW_COLOR> bead of light (NO giant swirling ribbon, NO floating detached object, NO smoke sweeping across legs or skirt). <WHICH_HAND> actively carries that tiny bead directly back to <SOURCE_ANCHOR>, touching it as the spark is absorbed completely inside and extinguishes 100 percent by 6.7s.
- 6.7s to 8.0s (Clean Settle After Zero Residual Glow): ONLY AFTER <PROP> and all light have completely vanished with zero remaining mist or particles anywhere, both empty hands glide gracefully back into the exact starting/ending idle pose, robes and hair settling softly.
[Style & Identity Guard] Strictly preserve the exact 3D Chinese donghua CG rendering style, PBR silk/skin luminescence, exact face likeness, <KEY_ACCESSORIES>, slow deliberate fluid motion, zero motion blur, and natural five-finger anatomy throughout.
```

---

## 4. Google Flow · Dedicated Walk / Greet / Jump Prompts (Optional Action Expansion)

- **`greet` (拱手行礼 / 挥手问候)**: Lock boots motionless, raise hands smoothly into xianxia cupped-fist salute (`抱拳/万福礼`) with subtle graceful nod and calm smile (`1.5s–5.0s`), then smoothly return to idle clasp by `8.0s`.
- **`moveRight` (轻步前行)**: Static side-angle or 3/4-front treadmill walking cycle (`in-place walking cycle on invisible treadmill, feet stepping cleanly in place while robes sway rhythmically, zero camera pan`). Set `allow_vertical_motion: false` so footline stays grounded.
- **`jump` (轻跃/御风小跳)**: Set `allow_vertical_motion: true` in `pet_spec.yaml` so `FrameAligner` preserves vertical lift instead of clamping feet to the floor!

---

## 5. Canon Weapon / Multi-Form Dual-Keyframe Templates (`A → B → B` + `B → A`)

Use whenever the character wields a specific canon weapon (e.g., 宝莲铃, 青竹蜂云剑, 古筝) or enters a persistent DesktopCompanion form (`forms` + `transformations`).

### 5A. GPT-Image 2.6 · Pose B Armed Master (`gpt-image-2.6-sunburst`)

Pass **approved Pose A (`<pet_id>-master.png`)** + **4K official weapon close-up** (`refs_4k/ref_weapon.png`) as reference images (`size="1024x1536"`).

```text
High-end 3D Chinese donghua CG full-body character render based strictly on the attached Pose A standing character image and the attached official 4K weapon close-up.

[Strict Camera, Body & Identity Lock]
- Keep the EXACT same character face, expression tone, hairstyle, outfit, camera angle, framing scale, lighting, and flat solid matte neutral gray background (#9EA1A8) as Pose A.
- Keep both <FOOTWEAR> planted in the exact same standing stance at the exact same floor position as Pose A. Zero floor shadow, zero gradient, zero particles outside the weapon.

[Weapon & Hero Pose Modification]
- Change ONLY the upper arms/hands pose to <ARMED_POSE, e.g. right hand gracefully holding the sword hilt angled at chest-to-waist height, left hand forming a refined two-finger sword seal>.
- Reproduce the EXACT canon weapon from the attached weapon reference with 100% fidelity: <WEAPON_HILT_GUARD_BLADE_ENGRAVINGS_COLOR>. Natural five-finger grip wrapping cleanly around the hilt.
```

*(After user approval, run `pet_pipeline align-keyframe --base <A_9x16> --target <B_raw> --output <B_9x16> --stage-temp` before uploading Pose B to Google Flow.)*

### 5B. Google Flow · Enter Form (`A → B`: Start = Pose A, End = Pose B)

```text
High-end 3D Chinese xianxia donghua CG character weapon-summon transition (8 seconds).
[Camera & Background Lock] Static locked-off tripod camera, zero camera movement, zero zoom, zero pan. Completely flat uniform unlit solid matte neutral gray background throughout, zero floor shadows.
[Anchor Lock] Both <FOOTWEAR> stay planted completely motionless on the exact same spot from start frame to end frame.
[Action (0.0s to 8.0s)] Starting from the calm unarmed standing pose in the start frame, <HAND> reaches cleanly to <ANCHOR_POUCH_OR_SCABBARD>, draws a compact <GLOW_COLOR> spiritual spark to hand/chest height where it smoothly condenses into the exact canon <WEAPON_NAME> shown in the end frame, settling crisply into the exact final armed stance by 8.0s with natural five-finger grip and zero motion blur.
```

### 5C. Google Flow · Armed Resident Loop (`B → B`: Start = Pose B, End = Pose B)

```text
High-end 3D Chinese xianxia donghua CG character armed idle/flourish loop (8 seconds).
[Camera & Background Lock] Static locked-off tripod camera, zero camera movement, zero zoom, zero pan. Completely flat uniform unlit solid matte neutral gray background throughout, zero floor shadows.
[Anchor & Weapon Lock] Both <FOOTWEAR> stay planted motionless. Strictly preserve the exact canon <WEAPON_NAME> shape, guard, hilt, and engravings from the start/end frame with zero morphing.
[Action] Subtle calm breathing, natural eye blink, soft breeze billowing sleeves and hair, and a refined <SUBTLE_WEAPON_GLOW_OR_WRIST_FLOURISH>, returning seamlessly to the exact Pose B stance by 8.0s.
```

### 5D. Google Flow · Exit Form (`B → A`: Start = Pose B, End = Pose A)

```text
High-end 3D Chinese xianxia donghua CG character weapon-dismiss transition (8 seconds).
[Camera & Background Lock] Static locked-off tripod camera, zero camera movement, zero zoom, zero pan. Completely flat uniform unlit solid matte neutral gray background throughout, zero floor shadows.
[Anchor Lock] Both <FOOTWEAR> stay planted completely motionless from start frame to end frame.
[Action (0.0s to 8.0s)] From the armed Pose B stance in the start frame, <FREE_HAND> sweeps gracefully across the <WEAPON_NAME>; the weapon cleanly shrinks/condenses in place into a single compact <GLOW_COLOR> light bead (no giant chaotic ribbons across the legs) guided directly back into <ANCHOR_POUCH_OR_SCABBARD>, extinguishing 100% by 6.5s before empty hands glide smoothly into the exact unarmed idle pose of the end frame by 8.0s.
```

---

## 6. Cultivator Wind-Glide Flight & Ultra-Fast 遁光 Templates (Song Yu / Nangong Wan Benchmark)

Use for flying xianxia cultivators (`moveRight`, `takeoffRight`, `landRight`, `burstRight`) with `mirrorOf` left aliases (`moveLeft`, `takeoffLeft`, `landLeft`, `burstLeft`) so both wandering and `sequences` auto-mirror cleanly at screen edges.

### 6A. GPT-Image 2.6 · Flight Pose Keyframe (`Pose F`, `gpt-image-2.6-sunburst`)

Pass approved **Pose A** (`<pet_id>-master.png`) on matte neutral gray (`#9EA1A8`), keeping identical face, costume, lighting, and scale:
- Character hovers gracefully slightly angled toward the **viewer's RIGHT**, torso poised upright with a gentle forward aerodynamic lean, legs tucked neatly together mid-air (feet slightly raised off ground, never kicking), hands held calmly (<HAND_FLIGHT_POSE>), long sleeves, ribbons, and hair streaming cleanly toward the **viewer's LEFT** as if gliding forward through rushing wind.
- Align `Pose F` onto `Pose A` (`align-keyframe`) with vertical lift offset if desired (`allow_vertical_motion: true` on takeoff/flight/land actions).

### 6B. Google Flow · High-Speed Wind-Glide Cruise (`F → F`: Start = Pose F, End = Pose F)

> **Critical Physics Rule for Full-Proportion 3D Characters**: Never write `"ZERO MOTION / COMPLETELY STILL"` (freezes hair and sleeves into a dead sticker with `<2%` pixel diff). Prompt as a high-speed donghua tracking shot in fierce headwind so the **head, torso, arms, and tucked legs stay rock-steady** (`Y-drift ≤ 3.5 px`) while hair, ribbons, wide sleeves, and skirt hem ripple vigorously backward (`12%–16%` pixel motion).

```text
High-end 3D Chinese xianxia donghua CG aerial wind-glide tracking loop (8 seconds).
[Camera & Background Lock] High-speed tracking camera locked steadily onto the flying cultivator facing toward the viewer's RIGHT; zero camera shake, zero zoom, zero pan drift. Completely flat uniform unlit solid matte neutral gray background (#9EA1A8), zero clouds, zero scenery, zero floor shadow.
[Poised Body + Fierce Headwind Cloth Motion] <CHARACTER_SHORT_DESC> glides smoothly forward through fierce rushing headwind with head, torso, calm forward gaze, hands, and neatly tucked legs held completely rock-steady and poised in place (no vertical bobbing, no rocking, no leg kicking). Strong continuous headwind rushes from right to left, vigorously rippling and streaming her/his long hair, sheer outer sleeves, waist ribbons, and lower skirt hem dynamically backward with crisp silk folds and occasional natural blink, returning seamlessly to the exact start/end frame.
[Style & Identity Guard] 100% 3D donghua CG fidelity, razor-sharp face and clothing contours, zero motion blur on face or torso, zero detached particles.
```

### 6C. Google Flow · Snappy Takeoff (`A → F`) & Landing (`F → A`)

- **`takeoffRight` (`A → F`)**: Start = Pose A (standing), End = Pose F (gliding right). Sample **12 frames @ 33ms** (`~0.40s`, `show_in_menu: false`, `allow_vertical_motion: true`), referenced via `takeoffAction` on `moveRight`.
- **`landRight` (`F → A`)**: Start = Pose F (gliding right), End = Pose A (standing). Sample **12 frames @ 33ms** (`~0.40s`, `show_in_menu: false`, `allow_vertical_motion: true`), referenced via `landAction` on `moveRight`.

### 6D. Google Flow · Direct Flash-to-Light 遁光 (`F → F`: Start = Pose F, End = Pose F)

```text
High-end 3D Chinese xianxia donghua CG ultra-fast spiritual light-dash (遁光) loop facing viewer's RIGHT (8 seconds).
[Camera & Background Lock] Locked tracking camera, completely flat uniform solid matte neutral gray background (#9EA1A8), zero floor shadow, zero scenery.
[Choreography]
- 0.0s–1.0s: From the poised mid-air Pose F flight stance, <CHARACTER_SHORT_DESC>'s full silhouette flashes instantaneously into pure cohesive <AURA_COLOR> spiritual light (NO slow crawling arcs, NO tornado/whirlwind, NO giant ring explosion).
- 1.0s–6.5s: The pure streamlined <AURA_COLOR> luminous comet streak blazes swiftly horizontally toward the viewer's RIGHT, maintaining a tight, bright, cohesive spiritual-light silhouette with clean trailing tail.
- 6.5s–8.0s: The luminous streak flashes cleanly and instantaneously back into <CHARACTER_SHORT_DESC>'s crisp full flying Pose F body with zero lingering mist by 8.0s.
```

*(Sample into `14 frames` with fast ramp `frameDurations` totaling `~0.55s–0.65s`, `role: burstMove`, `travelStartFrame: 2`, `travelEndFrame: 9`, `travelDistanceRatio: 0.5`, `minDistance: 280`, `maxVerticalRatio: 0.1`, `audio: true`, and un-premultiply studio gray backdrop contamination on luminous comet frames so both dark and light desktops stay 100% halo-free.)*

---

## 7. Wide-Canvas / 16:9 Addon-Pack Hero Spells (Dual-Track 9:16 FG + 16:9 Black-Void BG)

> **CRITICAL HARD-WON LESSON (Use Dual-Track Synthesis, Never Single-Track 16:9)**:
> Generating a character directly inside a 16:9 Flow video shrinks the character to ~25–30% frame height → blurry/off-model faces and sudden background pop-in. Always follow [wide-canvas-dual-track-pipeline.md](./wide-canvas-dual-track-pipeline.md): split every wide spell into **9:16 FG (character on matte gray, locked to `Pose A`)** + **16:9 BG (pure `#000000` black-void VFX, zero human figures)** across **3 closed-loop segments**, with dual-model (`GPT-Image 2.6` + `Gemini`) keyframe competition and user mockup sign-off before Flow!

### 7A. FG Intermediate Keyframe Prompt (`FG1` / `FG2`, `9:16`, Solid Matte Gray)

Pass approved `Pose A` (`1080×1920`) + `refs_4k/ref_front_face.png` + optional 4K canon action reference into BOTH `gpt_image_generate` (`gpt-image-2.6-sunburst`) and `image-generator` (Gemini):

```text
High-end 3D Chinese xianxia donghua CG character action keyframe matching the exact character identity, face, hair ornaments, costume, and standing scale/footline of the reference standing master (Pose A).
[Background Lock] Completely flat, unlit, solid uniform matte neutral gray studio background (#9EA1A8), zero floor shadow, zero gradient, zero scenery, zero background domain effects (keep the character clean for portrait matting).
[Pose & Climax] <CHARACTER_SHORT_DESC> holds the exact canon spell pose for <SPELL_NAME> (<EXACT_HAND_GESTURE_WEAPON_EXPRESSION>), full-body centered horizontally at the exact same footline and body height as Pose A so it aligns 1:1 seamlessly.
[Identity & Sharpness Guard] Razor-sharp 1:1 facial fidelity matching ref_front_face, crisp 5-finger hands, exact left/right costume asymmetry, zero painterly blur.
```

### 7B. BG Spell VFX Plate Prompt (`BG1` / `BG2`, `16:9`, Pure `#000000` Black Void, ZERO Character)

```text
Cinematic 16:9 widescreen 3D Chinese xianxia donghua spell VFX environment plate for <SPELL_NAME> on a PURE SOLID BLACK (#000000) background.
[Strict No-Character Rule] ZERO human figures, ZERO silhouettes, ZERO faces, ZERO floating character bodies — ONLY pure spell energy, <VFX_ELEMENTS_AND_COLOR_PALETTE>.
[Edge & Composition Lock] Leave a clean luminous central focal space around bottom-center (x=50%, bottom-anchored) where the 1:1 foreground character stands; ALL outer spell effects, mist, petals, rings, and glow MUST fade smoothly and completely to pure #000000 black well inside the 16:9 frame edges (ZERO rectangular border clipping, ZERO gray background tint) so black-screen unpremultiplication produces spotless straight-alpha transparency on both white (#FFFFFF) and dark (#11151F) desktops.
```

### 7C. Google Flow Dual-Track 3-Segment Lock (`Omni 1.2 Flash`)

- **FG Track (`9:16` Portrait, matte gray `#9EA1A8`)** — 3 segments (`Pose A → FG1`, `FG1 → FG2`, `FG2 → Pose A`):
  ```text
  High-end 3D Chinese xianxia donghua CG character spell animation seamlessly bridging the exact Start Frame to the exact End Frame.
  [Camera & Background Lock] Completely static locked camera, uniform flat matte neutral gray background (#9EA1A8), zero floor shadow, zero zoom/pan, constant character scale and footline.
  [Motion] Smooth, continuous, natural <SEGMENT_ACTION_DESCRIPTION> with crisp flowing hair, sleeves, and ribbons, zero pause/freeze mid-clip, razor-sharp face and 5-finger hands throughout.
  ```
- **BG Track (`16:9` Landscape, pure `#000000` black void, ZERO human figures)** — 3 segments (`BG0_black → BG1`, `BG1 → BG2`, `BG2 → BG0_black`):
  ```text
  Cinematic 16:9 3D Chinese xianxia donghua pure spell VFX animation on a completely pure solid black (#000000) void, bridging the exact Start Frame to the exact End Frame.
  [Strict Rules] ZERO human figures or silhouettes anywhere in frame; static locked camera; outer glow/particles stay cleanly inside the 16:9 edges fading to pure #000000 black.
  [Motion] <SEG1: organically bloom and materialize from pure black into the climax VFX / SEG2: sustain and surge the full spell VFX dynamically / SEG3: gracefully dissipate and dissolve back into complete pure #000000 black>.
  ```

### Mandatory Gates Before 4K Upscale & Packing
1. **Mockup Approval Gate**: Composite 16:9 `FG+BG` mockups + 1:1 face crops and get user approval BEFORE launching Flow.
2. **Seam-Only Static Trim + Rough Preview Gate**: Trim ONLY near-static head/tail frames at segment seams, present rough-composite MP4 preview (+ cohesive Flow Music BGM / official CV voice sidechain-ducked `-5` to `-6 dB`) for user sign-off BEFORE spending Flow `4K 已高清重塑` credits or Colab GPU hours.
3. **Colab 3-Tier Packing & 60fps Gate**: Run `tools/colab_wide_addon_build.py` (per-segment 60fps VFI before splicing → native 1152×2048 FG matting → physically-exact black-screen unpremultiplication + `0.55s` head/tail fade + 1:1 base-idle scale lock), audit dual-backdrop QA sheets (`#FFFFFF` & `#11151F`), and verify 60fps pacing with `tools/benchmark_wide_pacing.py --mode surface`.
