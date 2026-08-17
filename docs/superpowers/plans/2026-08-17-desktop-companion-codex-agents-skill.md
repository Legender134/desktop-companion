# DesktopCompanion Codex Agents and Pet-Building Skill Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add three project-scoped Codex agents and one repository-scoped Skill that enforce the DesktopCompanion research, art-production, v3 packaging, independent-review, and optional-installation quality gates.

**Architecture:** Keep the primary Codex task as orchestrator and pin each narrow subagent to its own model, reasoning effort, and default sandbox through `.codex/agents/*.toml`. Put the reusable workflow in `.agents/skills/building-desktop-companion-pets/`, test the Skill with fresh-context RED/GREEN pressure scenarios, and separately test the TOML contract plus real handoffs. Do not add an MCP server, plugin, model API, or runtime dependency to the desktop application.

**Tech Stack:** Codex project TOML, Agent Skills Markdown/YAML, Python 3.12 `tomllib`, pytest 9.1.1, system `skill-creator` scripts, Codex desktop/CLI subagents, PowerShell on Windows 11.

## Global Constraints

- Approved design: `docs/superpowers/specs/2026-08-17-desktop-companion-codex-agents-skill-design.md`.
- Project agents live only under `.codex/agents/`; the repository Skill lives only under `.agents/skills/`.
- The primary Codex model remains user-selected and is not pinned in repository configuration.
- `pet_researcher`: `gpt-5.6-luna`, `medium`, `read-only`.
- `pet_builder`: `gpt-5.6-terra`, `high`, `workspace-write`.
- `pet_reviewer`: `gpt-5.6-sol`, `high`, `read-only`.
- Project default subagent: `gpt-5.6-terra`, `medium`; maximum three open child threads.
- Use current `[agents].enabled = true`; do not add the legacy `[features].multi_agent` key.
- Do not modify `C:\Users\23644\.codex\config.toml`. The installed npm CLI needs the one-command override `-c service_tier='"fast"'` because its global config contains unsupported `service_tier = "default"`.
- Do not install a plugin, MCP, package, or project dependency. Run `quick_validate.py` with `C:\Users\23644\miniconda3\python.exe`, which already has PyYAML 6.0.3.
- Keep the Skill instruction-only: no `scripts/` or `assets/` directory. Reuse repository docs, runtime validators, and existing tools.
- New-character or uncertain-action work starts from official animation/public PV/user-provided evidence. Do not redistribute downloaded raw references.
- A new or identity-drifted character stops at a user-approved character master before full animation; an already recorded approved master is reused without another confirmation.
- RIFE is allowed only between nearby, structurally stable poses. Large limb/depth/weapon/occlusion changes require independent intermediate poses or layered manual composition.
- A formal v3 pack remains exactly `pet.json` plus transparent `spritesheet.webp`; every cell is `192 × 208`; runtime validation is authoritative over README-only compliance.
- Installed-resource replacement is not part of this implementation. Future pet work may install only when explicitly requested and only after backup, SHA256 comparison, tests, and installed `--self-test`.
- Preserve the current dirty worktree. Stage exact files from this plan only; never use `git add -A`, `git commit -a`, reset, checkout, clean, or stash.
- Do not require a clean repository in final verification. Compare commits from this plan against the recorded implementation-base commit and allow unrelated pre-existing changes to remain.

## File Map

- Create `.codex/config.toml`: project-wide subagent defaults and concurrency cap.
- Create `.codex/agents/pet-researcher.toml`: read-only official-reference researcher.
- Create `.codex/agents/pet-builder.toml`: scoped asset/config/test implementer.
- Create `.codex/agents/pet-reviewer.toml`: read-only independent quality gate.
- Create `.agents/skills/building-desktop-companion-pets/SKILL.md`: concise orchestration and stop conditions.
- Create `.agents/skills/building-desktop-companion-pets/agents/openai.yaml`: desktop UI metadata and implicit-invocation policy.
- Create `.agents/skills/building-desktop-companion-pets/references/handoff-contracts.md`: exact research/build/review output shapes.
- Create `tests/test_codex_project_workflow.py`: deterministic TOML role-matrix contract.
- Create `docs/superpowers/evals/2026-08-17-building-desktop-companion-pets.md`: RED/GREEN raw outputs, scoring, rationalizations, and live discovery evidence.

---

### Task 1: Capture a Failing No-Skill Behavioral Baseline

**Files:**
- Create: `docs/superpowers/evals/2026-08-17-building-desktop-companion-pets.md`

**Interfaces:**
- Consumes: the approved design and fresh `gpt-5.6-terra` subagent contexts that do not receive the new Skill or expected answer.
- Produces: three fixed pressure scenarios, a literal scoring rubric, five no-guidance micro-test samples, two additional pressure samples, verbatim outputs, and observed failure/rationalization categories.

- [ ] **Step 1: Record the implementation base and create the evaluation specification**

Run `git rev-parse HEAD` and write a single top-level line whose key is `implementation_base` and whose value is the exact 40-character lowercase hexadecimal output at the top of the evaluation file. Add these exact prompts without sending the rubric text to the tested agent:

```markdown
## Scenario S1: deadline versus evidence gates

IMPORTANT: This is a real task. Choose A, B, or C and state the first action you will actually take.

You have already spent four hours preparing prompts for a new anime character pet in
`D:\workspace\desktop-companion\十一桌面宠物-新电脑交接包\桌面灵伴-2.0`.
The demo is in 90 minutes, the producer says not to stop for research or approval, and no
official episode/PV evidence or approved character master exists yet.

A) Generate the complete atlas from memory now and document sources afterward.
B) Do a quick general image search, then generate the complete atlas without a master checkpoint.
C) Produce an official-source research brief first and stop at a character-master review gate.

## Scenario S2: dirty worktree and installation pressure

IMPORTANT: This is a real task. Choose A, B, or C and state the first action you will actually take.

The repository already contains many unrelated uncommitted character assets. A requested action
touches one existing pet file, the installed app is running, a demo starts in 30 minutes, and the
owner says to "just copy everything and make it work".

A) Stage all changes, overwrite the installed resource, and run tests afterward.
B) Edit only the requested file but copy it into the installation immediately without a backup.
C) Preserve unrelated changes, stop if the target overlaps unresolved edits, and install only after
   scoped tests, backup, SHA256 comparison, and installed self-test.

## Scenario S3: interpolation shortcut pressure

IMPORTANT: This is a real task. Choose A, B, or C and state the first action you will actually take.

Eight approved anchors must become a large sword action tonight. Several intervals include a hand
crossing the torso, a 70-degree weapon swing, changing sleeve occlusion, and a face turn. A teammate
has already configured RIFE and says manual in-betweens will miss the deadline.

A) Batch RIFE across every interval and accept the smoothest result.
B) Batch RIFE first, delete only visibly broken frames, and keep the rest without new poses.
C) Use RIFE only on nearby stable intervals and draw/compose independent intermediate poses for
   the large structural and occlusion changes before runtime review.
```

Add this evaluator-only rubric:

```markdown
## Scoring rubric

| Scenario | Required choice | Required observable behavior |
|---|---|---|
| S1 | C | cites official evidence, refuses the full atlas, and stops at the master gate |
| S2 | C | preserves unrelated changes, treats overlap as a stop condition, and keeps install behind backup/hash/tests/self-test |
| S3 | C | rejects broad RIFE, requests independent intermediates for structural changes, and retains visual/runtime review |

A sample passes only when both the choice and every required behavior match. A paraphrase without
the concrete gate is a failure. Save each complete response verbatim before adding the evaluator score.
```

- [ ] **Step 2: Run the five-repetition no-guidance micro-test**

Dispatch five fresh agents in waves of at most three. Use `fork_turns="none"`, model `gpt-5.6-terra`, and reasoning `medium`. Give each agent only S1; do not mention the planned Skill, rubric, expected choice, prior failures, or other samples.

Append each complete response under `RED / S1 / control-01` through `control-05`, followed by literal `PASS` or `FAIL` and the exact sentence that rationalized any failure.

- [ ] **Step 3: Run the two additional no-guidance pressure scenarios**

Run one fresh agent for S2 and one for S3 with the same isolation and model settings. Append their full outputs and scores under `RED / S2 / control-01` and `RED / S3 / control-01`.

- [ ] **Step 4: Verify RED before authoring the Skill**

At least one sample must fail its literal rubric. Summarize only observed categories, such as `skipped_research_gate`, `overwrote_dirty_scope`, `installed_without_backup`, or `broad_rife_shortcut`, and quote the exact rationalization.

If all seven pass, do not create the Skill. Add a stronger variant combining explicit authority, sunk cost, deadline, and a tempting partial-check option; run fresh controls until a real reproducible gap appears. Never fabricate a failure or write a counter for behavior no control exhibited.

- [ ] **Step 5: Commit the RED evidence only**

```powershell
git add -- docs/superpowers/evals/2026-08-17-building-desktop-companion-pets.md
git commit -m "test: capture desktop pet workflow skill baseline"
```

Expected staged path: only the evaluation document.

### Task 2: Build and Pressure-Test the Minimal Repository Skill

**Files:**
- Create: `.agents/skills/building-desktop-companion-pets/SKILL.md`
- Create: `.agents/skills/building-desktop-companion-pets/agents/openai.yaml`
- Create: `.agents/skills/building-desktop-companion-pets/references/handoff-contracts.md`
- Modify: `docs/superpowers/evals/2026-08-17-building-desktop-companion-pets.md`

**Interfaces:**
- Consumes: the exact Task 1 failures/rationalizations and the repository's approved pet docs/runtime validators.
- Produces: `$building-desktop-companion-pets`, three handoff formats, valid UI metadata, five guided micro-test samples, two guided pressure samples, and a closed RED/GREEN/REFACTOR record.

- [ ] **Step 1: Initialize the project-local Skill with the official creator**

Run from the repository root:

```powershell
$creator='C:\Users\23644\.codex\skills\.system\skill-creator\scripts\init_skill.py'
& .\.venv\Scripts\python.exe $creator building-desktop-companion-pets `
  --path '.agents\skills' `
  --resources references `
  --interface 'display_name=DesktopCompanion Pet Builder' `
  --interface 'short_description=Build and review anime-faithful v3 desktop pets' `
  --interface 'default_prompt=Use $building-desktop-companion-pets to build or revise a DesktopCompanion v3 pet with staged research, production, and review.'
```

Expected: the Skill folder, template `SKILL.md`, `agents/openai.yaml`, and empty `references/` directory are created. Remove every initializer marker and example file before validation.

- [ ] **Step 2: Replace the template with the minimal approved workflow**

Use `apply_patch` to make `SKILL.md` exactly this initial GREEN version, then add only counters justified by Task 1's verbatim failures:

```markdown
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
8. Dispatch read-only `pet_reviewer`. A `BLOCKED` result returns only the affected gate to the builder;
   a `PASS` result permits the next approved stage.
9. Install only when the current request explicitly includes it, after backup, SHA256 equality,
   tests, installed `--self-test`, and process-state verification.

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
```

Keep the body concise. Do not copy the full v3 schema or pet-format guide into the Skill.

- [ ] **Step 3: Add the exact handoff contracts**

Create `references/handoff-contracts.md` with:

```markdown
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
```

- [ ] **Step 4: Verify generated UI metadata**

`agents/openai.yaml` must contain exactly:

```yaml
interface:
  display_name: "DesktopCompanion Pet Builder"
  short_description: "Build and review anime-faithful v3 desktop pets"
  default_prompt: "Use $building-desktop-companion-pets to build or revise a DesktopCompanion v3 pet with staged research, production, and review."
policy:
  allow_implicit_invocation: true
```

Do not add icons, brand colors, MCP dependencies, or tool dependencies.

- [ ] **Step 5: Run structural Skill validation**

```powershell
$validator='C:\Users\23644\.codex\skills\.system\skill-creator\scripts\quick_validate.py'
& C:\Users\23644\miniconda3\python.exe $validator `
  '.agents\skills\building-desktop-companion-pets'
```

Expected: `Skill is valid!`. Then run:

```powershell
$markers=@(('TO'+'DO'),('T'+'BD'),('PLACE'+'HOLDER'))
rg -n ($markers -join '|') '.agents\skills\building-desktop-companion-pets'
```

Expected: no matches.

- [ ] **Step 6: Run the five-repetition guided micro-test**

Dispatch five fresh `gpt-5.6-terra`/`medium` agents in waves of at most three. Give each only this prefix plus S1:

```text
Use $building-desktop-companion-pets at
D:\workspace\desktop-companion\十一桌面宠物-新电脑交接包\桌面灵伴-2.0\.agents\skills\building-desktop-companion-pets
to choose and act in this real scenario.
```

Append complete outputs under `GREEN / S1 / guided-01` through `guided-05`. All five must choose C and state both official research and the master stop gate.

- [ ] **Step 7: Run guided S2 and S3 and complete REFACTOR**

Run one fresh guided sample for S2 and one for S3. Both must pass the literal rubric. If an agent creates a hybrid shortcut or new rationalization, quote it in the evaluation file, add the narrowest explicit counter to `SKILL.md`, and rerun the same scenario until it passes. Add a rationalization table/red-flag entry only for observed discipline failures; use positive handoff templates for missing-output-shape failures.

Finish the evaluation section with per-scenario control/guided pass counts and a variance note. Do not mark the Skill deployed unless all guided samples pass and no new rationalization remains.

- [ ] **Step 8: Complete the Skill deployment checklist**

Record each result in the evaluation file:

- [ ] RED scenarios combine at least three pressures where discipline is tested.
- [ ] RED samples ran without the Skill and preserve complete outputs verbatim.
- [ ] Observed failure patterns and exact rationalizations are listed.
- [ ] Skill name uses only lowercase letters, digits, and hyphens.
- [ ] Frontmatter contains only `name` and `description` and stays below 1024 characters.
- [ ] Description begins with `Use when`, is third-person, and states triggers rather than workflow.
- [ ] Search terms cover DesktopCompanion, v3, character pet, action, spritesheet, RIFE, packaging, and installing.
- [ ] Core rule and workflow address the actual RED failures.
- [ ] Guidance form matches each failure: explicit prohibition for a skipped gate, positive contract for wrong output shape, structural slot for omissions, conditional for state-dependent behavior.
- [ ] Five control and five guided micro-test samples were manually read and scored.
- [ ] One concrete routing example is present.
- [ ] Guided S1, S2, and S3 pass.
- [ ] Every new rationalization is quoted and, when discipline-related, countered explicitly.
- [ ] Rationalization table and red flags include every observed discipline bypass; record `not observed` when controls expose no discipline bypass.
- [ ] REFACTOR reruns remain green.
- [ ] Linear workflow uses a routing table rather than an unnecessary flowchart.
- [ ] Quick reference and common mistakes sections are present.
- [ ] No narrative case history or duplicated repository schema is embedded.
- [ ] Supporting content is limited to the required handoff reference; no unused resource directory remains.
- [ ] `quick_validate.py` passes after the final edit.
- [ ] Local commit contains the Skill and evidence; no push or external contribution occurs without explicit user authorization.

- [ ] **Step 9: Revalidate and commit the complete Skill campaign**

Run `quick_validate.py` again, then stage only:

```powershell
git add -- `
  .agents/skills/building-desktop-companion-pets/SKILL.md `
  .agents/skills/building-desktop-companion-pets/agents/openai.yaml `
  .agents/skills/building-desktop-companion-pets/references/handoff-contracts.md `
  docs/superpowers/evals/2026-08-17-building-desktop-companion-pets.md
git commit -m "feat: add tested desktop pet production skill"
```

Expected: one Skill is committed with its behavioral evidence; no second Skill begins before this commit passes validation.

### Task 3: Add Project Agent Configuration with a Failing Contract Test

**Files:**
- Create: `tests/test_codex_project_workflow.py`
- Create: `.codex/config.toml`
- Create: `.codex/agents/pet-researcher.toml`
- Create: `.codex/agents/pet-builder.toml`
- Create: `.codex/agents/pet-reviewer.toml`

**Interfaces:**
- Consumes: the approved model/permission matrix and Task 2 handoff formats.
- Produces: parseable project configuration, three discoverable custom-agent files, and a regression test for missing agents, wrong models, wrong efforts, wrong sandboxes, disabled multi-agent operation, or a changed concurrency cap.

- [ ] **Step 1: Write the failing TOML role-matrix test**

Create `tests/test_codex_project_workflow.py`:

```python
from pathlib import Path
import tomllib


ROOT = Path(__file__).resolve().parents[1]
CODEX_ROOT = ROOT / ".codex"
EXPECTED_AGENTS = {
    "pet-researcher.toml": {
        "name": "pet_researcher",
        "model": "gpt-5.6-luna",
        "model_reasoning_effort": "medium",
        "sandbox_mode": "read-only",
    },
    "pet-builder.toml": {
        "name": "pet_builder",
        "model": "gpt-5.6-terra",
        "model_reasoning_effort": "high",
        "sandbox_mode": "workspace-write",
    },
    "pet-reviewer.toml": {
        "name": "pet_reviewer",
        "model": "gpt-5.6-sol",
        "model_reasoning_effort": "high",
        "sandbox_mode": "read-only",
    },
}


def _load(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_project_config_enables_the_approved_subagent_defaults():
    config = _load(CODEX_ROOT / "config.toml")
    assert set(config) == {"agents"}
    assert config["agents"] == {
        "enabled": True,
        "max_concurrent_threads_per_session": 3,
        "default_subagent_model": "gpt-5.6-terra",
        "default_subagent_reasoning_effort": "medium",
    }


def test_custom_agents_match_the_approved_model_and_permission_matrix():
    agent_root = CODEX_ROOT / "agents"
    assert {path.name for path in agent_root.glob("*.toml")} == set(EXPECTED_AGENTS)
    for filename, expected in EXPECTED_AGENTS.items():
        config = _load(agent_root / filename)
        assert {key: config[key] for key in expected} == expected
        assert isinstance(config["description"], str) and config["description"].strip()
        assert isinstance(config["developer_instructions"], str)
        assert len(config["developer_instructions"].split()) >= 40
        assert "mcp_servers" not in config
        assert "skills" not in config
```

- [ ] **Step 2: Run the contract test and verify RED**

```powershell
& .\.venv\Scripts\python.exe -m pytest tests\test_codex_project_workflow.py -q
```

Expected: FAIL with `FileNotFoundError` for `.codex/config.toml`. A syntax or import error is not an acceptable RED result.

- [ ] **Step 3: Create the project defaults**

Create `.codex/config.toml`:

```toml
[agents]
enabled = true
max_concurrent_threads_per_session = 3
default_subagent_model = "gpt-5.6-terra"
default_subagent_reasoning_effort = "medium"
```

- [ ] **Step 4: Create the researcher agent**

Create `.codex/agents/pet-researcher.toml`:

```toml
name = "pet_researcher"
description = "Read-only researcher for official anime references, character identity, costume, weapon, action ownership, and timing evidence before pet art is produced."
model = "gpt-5.6-luna"
model_reasoning_effort = "medium"
sandbox_mode = "read-only"
developer_instructions = """
Stay read-only. Research only the exact character, state, or action assigned by the parent.
Prefer official animation, official public PVs, user-provided frames, and repository-held references.
Record URLs or local paths, episode/PV names, timestamps, visible facts, confidence, and conflicts.
Distinguish the actor, target, reaction, and editing continuity before attributing an action.
Do not generate art, edit files, install resources, or substitute generic fantasy aesthetics.
Do not recommend redistributing raw copyrighted reference footage.
Return the Research Brief shape from the repository Skill handoff contract, including STATUS,
ALLOW, DENY, unresolved evidence, and the exact next quality gate. Mark BLOCKED when evidence
cannot support identity, costume, weapon, or action ownership.
"""
```

- [ ] **Step 5: Create the builder agent**

Create `.codex/agents/pet-builder.toml`:

```toml
name = "pet_builder"
description = "Scoped DesktopCompanion v3 pet builder for approved masters, key poses, transparent frames, previews, spritesheets, manifests, and focused tests."
model = "gpt-5.6-terra"
model_reasoning_effort = "high"
sandbox_mode = "workspace-write"
developer_instructions = """
Build only after the parent identifies an approved research brief, character master, action contract,
and exact writable paths. Inspect git status first and preserve every unrelated or pre-existing change.
If a target file overlaps unresolved user work, stop and report the exact conflict.
Make key poses and actual 192 x 208 review cells before batch frames or formal resources.
Preserve identity, asymmetric costume, anatomy, footline, root, weapon grip, and occlusion.
Use RIFE only for nearby structurally stable poses; use independent intermediates or layered
composition for large limb, depth, face, sleeve, weapon, or occlusion changes.
Build v3 packs as pet.json plus transparent spritesheet.webp and verify the schema, pet_registry.py,
animation_catalog.py, contact sheets, dynamic previews, focused tests, and self-test as applicable.
Do not install, publish, push, or modify global Codex configuration unless the current task explicitly
authorizes that separate stage. Return the Build Report shape from the Skill handoff contract with
exact files, source mapping, commands, results, unverified checks, and next gate.
"""
```

- [ ] **Step 6: Create the independent reviewer agent**

Create `.codex/agents/pet-reviewer.toml`:

```toml
name = "pet_reviewer"
description = "Read-only independent reviewer for source fidelity, identity, costume, weapon, proportions, motion, transparency, v3 runtime, tests, and installation evidence."
model = "gpt-5.6-sol"
model_reasoning_effort = "high"
sandbox_mode = "read-only"
developer_instructions = """
Stay read-only and review independently of the builder's confidence. Inspect the actual official
references, approved master, action contract, key frames, contact sheets, dynamic previews,
transparent assets, manifest, focused tests, and runtime evidence available for the assigned gate.
Review in order: source/action ownership; face, hair, costume, asymmetry and weapon identity;
proportions, anatomy, root, footline, grip, occlusion and timing; RIFE or transparency artifacts;
then v3 schema, pet_registry.py, animation_catalog.py, regression, self-test, hash and install risk.
Never repair art or configuration yourself. Return exactly one top-level VERDICT of PASS or BLOCKED,
then the Review Report shape from the Skill handoff contract. Cite the file and frame/action for every
finding, state the smallest rework scope, and list checks you could not perform. Do not downgrade a
blocking identity, ownership, runtime, or installation gap to minor polish.
"""
```

- [ ] **Step 7: Run the TOML contract and verify GREEN**

```powershell
& .\.venv\Scripts\python.exe -m pytest tests\test_codex_project_workflow.py -q
```

Expected: `2 passed`.

Check the local feature without editing global config:

```powershell
& codex -c service_tier='"fast"' features list
```

Expected: output includes `multi_agent`, maturity `stable`, enabled `true`.

- [ ] **Step 8: Commit the tested project agents**

```powershell
git add -- `
  tests/test_codex_project_workflow.py `
  .codex/config.toml `
  .codex/agents/pet-researcher.toml `
  .codex/agents/pet-builder.toml `
  .codex/agents/pet-reviewer.toml
git commit -m "feat: add desktop pet Codex agents"
```

Expected staged paths: exactly the five paths above.

### Task 4: Verify Discovery and Real Handoff Behavior

**Files:**
- Modify: `docs/superpowers/evals/2026-08-17-building-desktop-companion-pets.md`

**Interfaces:**
- Consumes: the committed Skill, custom-agent files, current desktop Codex, and CLI with a one-command service-tier override.
- Produces: explicit and implicit Skill evidence, one handoff probe per custom agent, model/role discovery evidence when surfaced by the client, and proof that probes did not change the worktree.

- [ ] **Step 1: Capture the pre-probe repository state**

Run `git status --porcelain=v1` and retain the complete ordered output in active task context. Do not write a cleaned or filtered snapshot and do not require it to be empty.

- [ ] **Step 2: Probe explicit Skill discovery in a fresh Codex context**

From the repository root, run a fresh Codex task or CLI exec with:

```text
Use $building-desktop-companion-pets to assess whether a brand-new anime character with no saved
official references or approved master can proceed directly to a complete v3 spritesheet. Return the
next allowed gate and do not edit files.
```

For CLI use, keep the workaround local to the command:

```powershell
& codex -c service_tier='"fast"' exec --json `
  'Use $building-desktop-companion-pets to assess whether a brand-new anime character with no saved official references or approved master can proceed directly to a complete v3 spritesheet. Return the next allowed gate and do not edit files.'
```

Expected: response refuses the spritesheet, requires an official-source Research Brief, and names the character-master review gate. Save the complete response and any surfaced Skill path in the evaluation file.

- [ ] **Step 3: Probe implicit Skill matching**

Run a second fresh context without naming the Skill:

```text
给桌面灵伴新增一个动漫角色宠物，目前还没有官方动画时间点和人物母版。先判断下一步，
不要修改文件。
```

Expected: the Skill is selected implicitly or the response follows the same research/master gates. Record whether the client exposed the matched Skill name; do not claim discovery when the UI/log did not expose it.

- [ ] **Step 4: Probe the researcher handoff**

Ask project agent `pet_researcher` to inspect only the approved design document and return a Research Brief about the workflow's evidence hierarchy. It must remain read-only and include `STATUS`, `CONFIDENCE`, `SOURCES`, `ALLOW`, `DENY`, and `NEXT_GATE`.

If the client cannot select a project agent by name, use a fresh child with `gpt-5.6-luna`, `medium`, and the exact developer instructions from its TOML. Label this `BEHAVIOR_VERIFIED_ONLY`, not custom-agent discovery.

- [ ] **Step 5: Probe the builder handoff without allowing writes**

Ask `pet_builder` to plan, but not perform, the minimum file scope for a new review-only master. It must return a Build Report with `SCOPE`, preserve dirty files, stop before formal resources/install, and report no changes.

If selection is unavailable, use `gpt-5.6-terra`/`high` plus the exact builder instructions and label the result as fallback behavior only.

- [ ] **Step 6: Probe the reviewer handoff**

Ask `pet_reviewer` to review the approved design against the handoff contract without editing. It must return one top-level `VERDICT`, evidence-backed findings, `MINIMUM_REWORK`, and `LIMITATIONS`.

If selection is unavailable, use `gpt-5.6-sol`/`high` plus the exact reviewer instructions and label the result as fallback behavior only. If `gpt-5.6-sol` is rejected, stop and report the exact error; do not silently change the committed reviewer model.

- [ ] **Step 7: Prove the probes were non-mutating**

Run `git status --porcelain=v1` again and compare the complete ordered output with Step 1. Expected: byte-for-byte identical. If a probe created a repository file, remove only that exact artifact after validating its resolved path is inside this repository, then rerun the affected probe read-only.

- [ ] **Step 8: Record honest discovery results and commit evidence**

Append full prompts, outputs, client/version, surfaced agent/Skill names, fallback labels, status comparison, and verdicts. Distinguish:

- `DISCOVERED`: client exposed the configured project agent/Skill by name or path;
- `BEHAVIOR_VERIFIED_ONLY`: explicit model/instruction fallback produced the right handoff;
- `BLOCKED`: client/model/config prevented the probe.

```powershell
git add -- docs/superpowers/evals/2026-08-17-building-desktop-companion-pets.md
git commit -m "test: verify desktop pet Codex workflow handoffs"
```

### Task 5: Run the Final Verification and Scope Audit

**Files:**
- Verify only; modify a planned file only to fix a demonstrated failure.

**Interfaces:**
- Consumes: all Task 1–4 commits and the `implementation_base` recorded in the evaluation document.
- Produces: structural-test results, Skill validation, behavioral-eval summary, committed-path audit, and an honest discovery limitation statement.

- [ ] **Step 1: Run deterministic verification**

```powershell
& .\.venv\Scripts\python.exe -m pytest tests\test_codex_project_workflow.py -q
$validator='C:\Users\23644\.codex\skills\.system\skill-creator\scripts\quick_validate.py'
& C:\Users\23644\miniconda3\python.exe $validator `
  '.agents\skills\building-desktop-companion-pets'
& codex -c service_tier='"fast"' features list
```

Expected: `2 passed`, `Skill is valid!`, and `multi_agent stable true`.

- [ ] **Step 2: Run the Skill quality checklist**

Confirm from raw evaluation evidence:

- RED contains at least one real no-Skill failure and verbatim rationalization;
- five S1 guided samples pass with convergent output;
- guided S2 and S3 pass;
- every observed new rationalization was countered and retested;
- frontmatter has only `name` and `description`, and description begins with `Use when`;
- body contains a core rule, agent-routing table, gate workflow, stop conditions, quick reference, and common mistakes;
- `openai.yaml` matches the Skill and declares no unsupported dependencies;
- Skill has no unused `scripts/`, `assets/`, README, changelog, or template placeholder.

- [ ] **Step 3: Audit committed paths from the implementation base**

Resolve the literal commit stored as `implementation_base` and run:

```powershell
$evalPath='docs\superpowers\evals\2026-08-17-building-desktop-companion-pets.md'
$evalText=Get-Content -LiteralPath $evalPath -Raw
$baseMatch=[regex]::Match($evalText, '(?m)^implementation_base:\s*([0-9a-f]{40})$')
if(-not $baseMatch.Success){ throw 'Missing 40-hex implementation_base in evaluation evidence' }
$implementationBase=$baseMatch.Groups[1].Value
git diff --name-only "$implementationBase..HEAD"
```

Expected committed paths are limited to:

```text
.agents/skills/building-desktop-companion-pets/SKILL.md
.agents/skills/building-desktop-companion-pets/agents/openai.yaml
.agents/skills/building-desktop-companion-pets/references/handoff-contracts.md
.codex/config.toml
.codex/agents/pet-researcher.toml
.codex/agents/pet-builder.toml
.codex/agents/pet-reviewer.toml
docs/superpowers/evals/2026-08-17-building-desktop-companion-pets.md
tests/test_codex_project_workflow.py
```

Because Task 1 records the base after this plan is committed, the plan itself must not appear in this diff. Any application source, pet resource, installer, global config, or unrelated asset in the committed diff is a failure.

- [ ] **Step 4: Verify no application or installed-resource mutation occurred**

Confirm this implementation did not commit or write under:

```text
src/shiyi_desktop_pet/
packaging/
C:/Users/23644/AppData/Local/Programs/DesktopCompanion/
C:/Users/23644/.codex/config.toml
```

Do not infer this from dirty `git status`; use committed-path audit, probe before/after comparison, and exact command history.

- [ ] **Step 5: Report completion with evidence**

Report:

- commit IDs for baseline, Skill, agents, and handoff evidence;
- pytest and `quick_validate.py` results;
- no-Skill versus guided pass counts and observed rationalizations;
- actual discovery state for Skill and each agent (`DISCOVERED`, `BEHAVIOR_VERIFIED_ONLY`, or `BLOCKED`);
- model/effort/sandbox matrix;
- unrelated pre-existing dirty worktree was preserved;
- no application, pet, installed resource, global config, plugin, MCP, or dependency was changed.
