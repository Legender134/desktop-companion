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

## 7. Wide-Canvas / 16:9 Addon-Pack Hero Spells (Mandatory 1-on-1 Alignment & Face-Sharpness Rules)

> **CRITICAL HARD-WON LESSON (Do NOT Repeat Previous Wide-Spell Failures)**:
> Never batch-generate wide-canvas (`16:9` / `addon-packs`) actions autonomously! Previous wide actions failed because: (a) the choreography diverged from what the user actually envisioned for the canon scene, (b) the character was placed too far back/small in the 16:9 frame so her face turned blurry and off-model, and (c) multi-action takes were packed without per-action 1:1 face-crop rejection.

### Mandatory Pre-Generation Checklist (One Action at a Time)
1. **1-on-1 Scene Spec Lock**: Before generating a single keyframe or video, confirm with the user for **that specific action**:
   - Exact canon scene / episode reference & camera angle,
   - Logical canvas aspect ratio & character placement (left/center/right, standing vs levitating),
   - **Minimum character height budget** (keep character large enough in the 16:9 frame that face & hair ornaments retain crisp, unmistakable donghua likeness — never shrink the character into a tiny blurry silhouette just to fit giant background scenery!),
   - Exact VFX geometry, color palette, timing arc, and seamless return to idle.
2. **Keyframe & Base-Take 1:1 Face-Crop Gate (Before 4K Upscale)**:
   - Crop the character's face at **1:1 native pixel scale** from both the GPT-Image 16:9 keyframe AND at least 4 timestamps (`0.5s`, `2.5s`, `5.0s`, `7.5s`) of the base Flow take, and compare side-by-side against `refs_4k/ref_front_face.png` and approved Pose A.
   - **HARD FAIL & REDO immediately** on ANY face softness, identity drift, melted ornaments, extra fingers, camera zoom/pan drift, or unaligned VFX — never rationalize blur as "wide shot distance".
3. **Strict Matte Studio Background & Clean VFX Boundary**:
   - Keep the exact flat unlit matte neutral gray (`#9EA1A8`) background with ZERO painted scenery, ZERO sky/clouds, ZERO ground horizon, and ZERO clipping of spell halos/weapons at the 16:9 frame edges so `BiRefNet_HR-matting` + optical FX rescue stays spotless on both `#FFFFFF` and `#11151F` desktops.
4. **User Per-Action Approval Before Packing/Publishing**:
   - Show the user the finished wide clip / matted preview for each action individually; only package or publish `addon-packs` after explicit user sign-off.
