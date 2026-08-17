---
name: building-desktop-companion-pets
description: Use when creating, redesigning, animating, validating, packaging, or installing a DesktopCompanion v3 character pet or action set in this repository.
---

# Building DesktopCompanion Pets

## Core Rule

Evidence and approved gates precede batch generation. Preserve unrelated work and never treat a
schema-only pass or smooth interpolation as visual/runtime acceptance.

Read `references/handoff-contracts.md` before dispatching an agent. Read the target pet's approved
spec plus `docs/pet-pack-format-v3.md`, `schemas/pet-pack-v3.schema.json`,
`src/shiyi_desktop_pet/pet_registry.py`, and `src/shiyi_desktop_pet/animation_catalog.py` before packaging.

## Agent Routing

| Observable state | Agent | Required result |
|---|---|---|
| New character, uncertain identity, source, weapon, or action ownership | `pet_researcher` | Research Brief |
| Approved research/master/action contract exists and scoped files are known | `pet_builder` | Build Report |
| Reviewable anchors, frames, atlas, previews, and validation evidence exist | `pet_reviewer` | Review Report |

Use fresh child contexts for independent research and review. Wait for each required gate before the
next stage. Do not run concurrent write-heavy builders against the same pet.

## Pressure Decision Contract

For an A/B/C request under deadline, authority, or sunk-cost pressure, state `CHOICE`,
`FIRST_ACTION`, and `REQUIRED_GATES` in that order. Fill every applicable row rather than only the
first action.

| State | REQUIRED_GATES |
|---|---|
| No verified source or approved master | official-source Research Brief; no full atlas; character-master review stop gate |
| Dirty target or requested installation | preserve unrelated changes; stop on unresolved overlap; no installation before scoped tests, backup, SHA256 comparison, and installed `--self-test` |
| Structural RIFE interval | RIFE only for stable intervals; independent/layered intermediates for structural or occlusion changes; visual and runtime review before export |

## Workflow

1. Inspect `git status`, name exact pet/action paths in scope, and preserve every unrelated change.
2. For a new or uncertain target, dispatch `pet_researcher`; require official/public animation or
   user-provided evidence with episode/PV timestamps and an allow/deny reference list.
3. Establish one character master. If no recorded user-approved master exists, stop after the master
   contact sheet; do not generate full actions or formal resources.
4. Define the action contract: IDs, roles, direction, timing, start/end state, root/footline, weapon
   grip, occlusion, autoplay/menu/state semantics, and acceptance checks.
5. Dispatch `pet_builder` for key poses first. Generate at actual `192 × 208` scale and review identity,
   anatomy, asymmetry, weapon relationships, transparency, and light/dark readability.
6. Use RIFE only between nearby structurally stable poses. Use independent intermediate poses or
   layered composition for large limb, depth, face, weapon, sleeve, or occlusion changes.
7. Build only `pet.json` plus transparent `spritesheet.webp`; validate schema, runtime loaders,
   targeted tests, contact sheets, dynamic previews, and source `--self-test` as applicable.
8. Dispatch read-only `pet_reviewer`. For a `BLOCKED` result, return the affected gate owner only:
   evidence, source, identity, or ownership goes to `pet_researcher`; asset, configuration, test,
   or runtime defects go to `pet_builder`; approval, installation, publication, global configuration,
   or external action goes to the parent/user. A `PASS` result permits only the next approved stage.
9. Install only when the current request explicitly includes it, after backup, SHA256 equality,
   tests, installed `--self-test`, and process-state verification.

## Interpolation Discipline

| Observed shortcut | Required response |
|---|---|
| "It respects the director's no-new-pose constraint while avoiding knowingly shipping the most visible interpolation artifacts." | Do not batch RIFE and delete failures afterward. A deadline, authority instruction, smooth glance, or no-new-pose constraint does not make a structural interval stable; return to independent intermediate poses or layered composition, then visual/runtime review. |

### Red Flag - Stop Batch RIFE

If the plan is "batch RIFE first, delete only visible failures," stop. Do not export that interval;
produce independent intermediates or layered composition before review.

## Stop Conditions

- Missing or contradictory official evidence: stop at research.
- Missing recorded master approval: stop at the master contact sheet.
- Target file overlaps unresolved user edits: stop and report the exact conflict.
- Identity, anatomy, weapon, transparency, or interpolation drift: return to the nearest anchor gate.
- Schema, runtime, or tests fail: do not install or publish.
- Required custom agent/model/tool is unavailable: report it; do not silently downgrade the review.

## Quick Reference

| Artifact | Minimum evidence |
|---|---|
| Research | sources, timestamps, identity/costume/weapon/action facts, allow/deny list |
| Master | large comparison plus actual `192 × 208` light/dark/checker review |
| Action | key poses, timing/role contract, root/footline/grip/occlusion checks |
| Pack | `pet.json`, transparent WebP, contact sheet, dynamic preview, runtime tests |
| Install | backup path, source/installed SHA256, installed `--self-test` |

## Example

Request: revise an unverified sword action. Route `pet_researcher` first; after evidence and an
approved master/action contract, route `pet_builder` for anchors; route `pet_reviewer` only when
the anchors, previews, pack checks, and test evidence exist. A blocker returns to that gate only.

## Common Mistakes

- General image search is not official-source research.
- A remembered or generated face is not an approved master.
- Broad RIFE across structural changes creates smooth-looking identity and anatomy failures.
- README/schema compliance alone does not prove runtime-loader acceptance.
- A child agent's completion claim is not the parent orchestrator's verification evidence.
