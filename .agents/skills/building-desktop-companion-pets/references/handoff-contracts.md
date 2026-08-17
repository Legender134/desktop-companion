# Agent Handoff Contracts

## Research Brief

1. `STATUS`: `READY` or `BLOCKED`.
2. `CONFIDENCE`: `high`, `medium`, or `low`, with one-sentence reason.
3. `SOURCES`: official URL or local user reference, episode/PV, timestamp, and observed fact.
4. `IDENTITY`: face, hair, costume layers, asymmetry, palette, and proportions.
5. `WEAPON_AND_ACTION`: ownership, hand, geometry, start/end state, rhythm, and occlusion.
6. `ALLOW`: evidence-backed details the builder may use.
7. `DENY`: misattributed, fan-created, uncertain, or non-redistributable details.
8. `NEXT_GATE`: the exact artifact that may be produced next.

## Build Report

1. `STATUS`: `READY_FOR_REVIEW` or `BLOCKED`.
2. `APPROVED_INPUTS`: research brief, master, action contract, and immutable assets used.
3. `SCOPE`: exact files changed; confirm unrelated dirty files were untouched.
4. `SOURCE_MAP`: each source fact mapped to a master feature, key pose, or action interval.
5. `OUTPUTS`: master/key frames, transparent frames, contact sheets, previews, pack paths.
6. `VALIDATION`: exact commands, exit codes, pass counts, hashes, and manual checks.
7. `UNVERIFIED`: every skipped or unavailable check.
8. `NEXT_GATE`: reviewer input set or precise blocking condition.

## Review Report

1. `VERDICT`: exactly `PASS` or `BLOCKED`.
2. `BLOCKERS`: identity/source ownership/runtime/install blockers with file and frame/action evidence.
3. `SERIOUS`: costume, weapon, anatomy, timing, occlusion, transparency, and interpolation defects.
4. `MINOR`: non-blocking polish only.
5. `VALIDATED`: references, artifacts, tests, and runtime evidence actually inspected.
6. `MINIMUM_REWORK`: the smallest master, anchor, interval, config, or test scope to repeat.
7. `LIMITATIONS`: checks that could not be performed even when the verdict is `PASS`.
