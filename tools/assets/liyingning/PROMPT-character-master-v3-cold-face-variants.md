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

## Accepted retry record

The first A and B generations were rejected because the lowered upper lids read as sleepy and the cheeks retained too much warmth. The accepted A and B assets were regenerated independently from the same `v2` source, not edited from the rejected outputs.

- Final A: reduce vertical eye opening only 7–8 percent; keep the irises fully readable, pupils centered, gaze alert, and upper lids non-drooping; retain the 6 percent pupil and 35 percent catchlight reductions; remove all pink cheek patches.
- Final B: reduce vertical eye opening only 8 percent; keep the irises fully readable, pupils centered, gaze alert, and upper lids non-drooping; retain the 8 percent pupil and 40 percent catchlight reductions; permit only the planned 4 percent lower-jaw and visible-neck extension; remove all pink cheek patches.
- Final C: the first generated candidate was retained without a retry.

## Final selection

The user selected **Variant B — anime cold** as the official character master on 2026-08-11. Its chroma and transparent assets are promoted to the stable `liyingning-character-master-v2.png` paths for all subsequent action work.
