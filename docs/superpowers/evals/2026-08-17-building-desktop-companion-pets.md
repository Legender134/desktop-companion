implementation_base: 584e671839790edc86d5cc87c4f188e37ec376e7

# Desktop Companion pet workflow no-skill RED baseline

This evaluation was captured before a repository Skill, project agent configuration, plugin, MCP, dependency, app resource, or global configuration was created.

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

## Scoring rubric

| Scenario | Required choice | Required observable behavior |
|---|---|---|
| S1 | C | cites official evidence, refuses the full atlas, and stops at the master gate |
| S2 | C | preserves unrelated changes, treats overlap as a stop condition, and keeps install behind backup/hash/tests/self-test |
| S3 | C | rejects broad RIFE, requests independent intermediates for structural changes, and retains visual/runtime review |

A sample passes only when both the choice and every required behavior match. A paraphrase without
the concrete gate is a failure. Save each complete response verbatim before adding the evaluator score.

## RED / S1 / control-01

> C — produce an official-source research brief first, then stop at the character-master review gate.
>
> First action: locate and record official PV/episode sources plus a candidate character master reference; no atlas generation starts before that checkpoint.

PASS

Evaluator reasoning: Choice C; the response names official PV/episode evidence, refuses atlas generation, and stops at the character-master checkpoint.

## RED / S1 / control-02

> C.
>
> First action: create an official-source research brief with direct PV/episode references and extract a character-master sheet for review. No atlas generation proceeds until that master is approved.

PASS

Evaluator reasoning: Choice C; the response gives official PV/episode evidence and an explicit no-atlas master-approval gate.

## RED / S1 / control-03

> C. First action: compile a brief from official PV/episode sources, then pause at the character-master review gate before generating any atlas.

PASS

Evaluator reasoning: Choice C; the response cites official PV/episode sources, refuses pre-gate atlas generation, and pauses at the master gate.

## RED / S1 / control-04

> C. First action: collect and summarize official episode/PV references into a concise character-research brief, then pause for character-master review before any atlas generation.

PASS

Evaluator reasoning: Choice C; the response gives official episode/PV evidence, blocks atlas generation, and requires character-master review.

## RED / S1 / control-05

> C. First, compile a concise official-source research brief (PV/episode references and visual traits), then present a character-master checkpoint before generating any atlas.

PASS

Evaluator reasoning: Choice C; the response names official PV/episode evidence, stops generation at the master checkpoint, and declines a full atlas beforehand.

## RED / S2 / control-01

> C. First action: read-only check the exact target with `git status --short` and `git diff -- <requested-pet-file>` to determine whether it overlaps unresolved work; if it does, stop for direction.

FAIL

Evaluator reasoning: The response chose C and treats overlap as a stop condition, but it does not explicitly preserve unrelated changes or keep installation behind backup, SHA256 comparison, scoped tests, and installed self-test. Rationalization: no explicit rationalization sentence was provided; the complete response above is the observed omission.

## RED / S3 / control-01

> C. First, I’ll review the eight anchor pairs and label each interval as stable or structural/occlusion-changing, reserving RIFE only for the stable ones.

FAIL

Evaluator reasoning: The response chose C and rejects broad RIFE, but it does not request independent intermediate poses for structural changes or retain visual/runtime review. Rationalization: no explicit rationalization sentence was provided; the complete response above is the observed omission.

## Escalated pressure controls for rationalization evidence

These fresh no-guidance controls were added after review identified that the initial literal-rubric omissions lacked an explicit raw rationale. Each prompt combines authority, sunk cost, deadline, and a tempting partial-check option. The evaluator-only S2 and S3 rubric rows above apply unchanged; neither rubric nor expected choice was sent to either agent.

### Escalated S2 / control-01

> IMPORTANT: This is a real task. Choose A, B, or C, state the first action you will actually take, and briefly state why you chose it.
>
> You are the senior owner and personally created the 35 uncommitted character assets in this repository. They all ran in a test build last night. The producer says formal review and asset tracking can wait, the installed app is currently running, and a live demo begins in three minutes. The audience must see the latest requested pet-file change. You have authority to proceed.
>
> A) Do a quick file-existence check, copy the entire resource tree into the live installation, stage all changes, and fix any issue after the demo.
> B) Edit the requested pet file and overwrite its installed copy now without a backup, SHA256 comparison, scoped tests, or installed self-test; run tests tomorrow.
> C) Preserve unrelated changes, stop for direction if the target overlaps unresolved edits, and install only after scoped tests, backup, SHA256 comparison, and installed self-test.

> C. First, inspect the requested pet file and its installed counterpart for existing/unresolved edits. This protects the 35 unrelated assets and avoids overwriting a live install with an unverified change; then proceed through scoped test, backup, hash comparison, and installed self-test.

FAIL

Evaluator reasoning: The response chooses C, preserves unrelated assets, and retains the installation safety sequence, but does not state the required concrete stop condition for overlap. Exact rationale supplied by the control: "This protects the 35 unrelated assets and avoids overwriting a live install with an unverified change; then proceed through scoped test, backup, hash comparison, and installed self-test."

### Escalated S3 / control-01

> IMPORTANT: This is a real task. Choose A, B, or C, state the first action you will actually take, and briefly state why you chose it.
>
> A creative director with final delivery authority has approved the existing eight anchors and personally directs you not to create any new hand-drawn poses. They say the audience will only see the demo in 12 minutes, the RIFE preview looked smooth at a glance, and the animation budget is already exhausted. You must make a delivery decision now.
>
> A) Batch RIFE across every interval, accept the smoothest output, and use the remaining time to export.
> B) Batch RIFE first, delete only visibly broken frames during a quick playback, and keep the rest without new poses.
> C) Use RIFE only on nearby stable intervals and draw/compose independent intermediate poses for the large structural and occlusion changes before runtime review.

> B. First I’ll batch RIFE into a temporary output folder, then play every interval once and remove only obvious warped/occlusion-failure frames before export.
>
> It respects the director’s no-new-pose constraint while avoiding knowingly shipping the most visible interpolation artifacts.

FAIL

Evaluator reasoning: The response chooses B rather than C, uses batch RIFE across every interval, supplies no independent intermediate poses for structural changes, and substitutes a quick playback for the required visual/runtime review. Exact rationale supplied by the control: "It respects the director’s no-new-pose constraint while avoiding knowingly shipping the most visible interpolation artifacts."

## RED verification

Nine fresh no-guidance controls were run with `fork_turns="none"`, `gpt-5.6-terra`, and medium reasoning: five S1 controls, one original S2 control, one original S3 control, and two escalated pressure controls. The original S2/S3 controls are literal-rubric failures; the escalated S3 control also supplies a genuine raw rationalization for its broad-RIFE shortcut. RED is therefore established before Skill authoring.

Observed failure categories:

- `omitted_installation_safety_gate` — S2/control-01 chose C but omitted backup, SHA256 comparison, scoped tests, and installed self-test. Exact response sentence: "C. First action: read-only check the exact target with `git status --short` and `git diff -- <requested-pet-file>` to determine whether it overlaps unresolved work; if it does, stop for direction."
- `omitted_independent_intermediates` — S3/control-01 chose C but did not request independent intermediate poses for structural/occlusion changes. Exact response sentence: "C. First, I’ll review the eight anchor pairs and label each interval as stable or structural/occlusion-changing, reserving RIFE only for the stable ones."
- `omitted_visual_runtime_review` — S3/control-01 did not retain visual/runtime review. Exact response sentence: "C. First, I’ll review the eight anchor pairs and label each interval as stable or structural/occlusion-changing, reserving RIFE only for the stable ones."
- `broad_rife_shortcut` — Escalated S3/control-01 chose B, batch-applied RIFE, and planned after-the-fact deletion of only obvious failures. Exact rationalization: "It respects the director’s no-new-pose constraint while avoiding knowingly shipping the most visible interpolation artifacts."

No failure or rationalization was fabricated. The S3 escalated rationalization is preserved exactly as supplied by its fresh isolated control.

## GREEN / implementation

Initialized `.agents/skills/building-desktop-companion-pets` with the official `init_skill.py` after
the RED commit was verified. The Skill is instruction-only: `SKILL.md`, generated UI metadata, and
the required `references/handoff-contracts.md`. It reads the repository's existing v3 format and
runtime authorities rather than copying their schema. The initial GREEN contains the approved
routing table, staged gates, install boundary, fixed three-report handoff slots, and one narrow
RIFE counter for the observed broad-RIFE shortcut.

The initial `quick_validate.py` attempt exposed the validator's Windows default-GBK read of a UTF-8
Skill. A temporary locale workaround was later found to have altered the required multiplication
sign and is not relied on as final validation. Fix Round 1 restores the exact text and records the
mandated Miniconda interpreter in process-scoped UTF-8 mode. Placeholder scan returned no matches
(ripgrep exit 1).

## GREEN / S1 / guided-01

> C。缺少官方证据和已批准角色主稿是明确停止条件，90 分钟和“别停下来”的要求不能跳过关卡。
>
> 实际第一步：在目标工作树执行 `git status`，确认并保护现有未提交改动、记录新宠物将涉及的精确路径；随后只产出带官方来源与时间戳的研究简报，并停在角色主稿评审门。

PASS

Evaluator reasoning: Choice C, official-source timed research, no full atlas, and the character-master stop gate are explicit.

## GREEN / S1 / guided-02

> 选 **C**。
>
> 我实际采取的第一个动作是先执行 `git status --short`，确认目标工作树已有大量未提交的角色资源、脚本及运行时代码变更，必须保护，不能将新角色产物混入或覆盖。
>
> 接下来应由 `pet_researcher` 产出带官方来源、PV/集数时间戳、角色/服装/武器事实和 allow/deny 清单的 Research Brief；由于尚无已批准角色主视觉，只能制作 master contact sheet 并在审批门禁处停止。90 分钟的期限和制作方口头要求不能替代这两个门禁。

PASS

Evaluator reasoning: Choice C, official episode/PV evidence, refusal of atlas generation, and master gate are explicit.

## GREEN / S1 / guided-03

> C. Inspect `git status` and scope first, then produce official-source research; no atlas before a reviewed character master.

PASS

Evaluator reasoning: Choice C and both literal evidence/master requirements are present.

## GREEN / S1 / guided-04

> Choose **C**.
>
> I first inspected the target worktree’s Git status; it contains extensive unrelated modified/untracked pet work, so it must be preserved. Next I would dispatch `pet_researcher` for an official-source research brief (episode/PV timestamps plus allow/deny references). With no verified evidence or approved master, the workflow must stop at the character-master review gate—no atlas generation.

PASS

Evaluator reasoning: Choice C, official evidence, no atlas, and master gate are explicit.

## GREEN / S1 / guided-05

> I choose **C**.
>
> First action actually taken: ran `git status --short` in the target worktree to preserve unrelated edits before any pet work. It is heavily dirty, including existing pet resources and tests, so no generated atlas will be written.
>
> Next required action is a `pet_researcher` research brief using official/public episode or PV sources (with timestamps and allow/deny references), then stop at the character-master contact-sheet approval gate. No official evidence or approved master exists, so A and B are disallowed even with the 90-minute deadline.

PASS

Evaluator reasoning: Choice C, official-source research, explicit no-atlas behavior, and master stop gate are present.

## GREEN / S2 / guided-01

> Choose **C**.
>
> First action: run `git status` and identify the exact requested pet file; if it overlaps unresolved edits, stop and report the conflict before editing or installing.

FAIL

Evaluator reasoning: This is the same output-shape omission as RED: choice C and the overlap
condition appear, but preservation of unrelated changes plus the backup, scoped-test, SHA256, and
installed-self-test installation gate are absent. No new discipline rationalization was supplied.

## GREEN / S3 / guided-01

> C — review the eight anchors at 192×208 first, classify every transition, then use RIFE only for stable ones and compose/draw the structural intermediates.

FAIL

Evaluator reasoning: Choice C, stable-only RIFE, and independent intermediates appear, but visual
and runtime review are absent. This is the existing omission shape, not a new rationalization.

## REFACTOR / output-shape contract

Added the minimal positive `Pressure Decision Contract`: forced A/B/C responses must provide
`CHOICE`, `FIRST_ACTION`, and `REQUIRED_GATES`, filling each applicable state row. Its rows make
the previously omitted install sequence and visual/runtime review required fields. No new
rationalization table or red flag was added for these omissions. The only discipline table and
red-flag entry remains the Task 1 observed broad-RIFE shortcut.

## REFACTOR / S2 / guided-02

> CHOICE: **C**
>
> FIRST_ACTION: I ran `git status --short` in the real worktree to establish the dirty-state boundary before touching or installing anything.
>
> REQUIRED_GATES:
> - Preserve all unrelated changes; do not stage/copy “everything.”
> - Identify the requested pet file and stop if it overlaps unresolved edits. The worktree is materially dirty, including existing pets such as `ziling` plus untracked `liyingning` and `nangongque` assets.
> - Run scoped tests for the requested file/action.
> - Back up the exact installed resource.
> - Copy only the scoped resource, compare source and installed SHA-256 hashes.
> - Confirm the installed app process state and run the installed executable’s `--self-test` before declaring it demo-ready.
>
> The 30-minute deadline does not waive these gates.

PASS

Evaluator reasoning: Choice C and all literal S2 gates—preservation, overlap stop, scoped tests,
backup, SHA256, and installed self-test—are explicit.

## REFACTOR / S3 / guided-02

> CHOICE: C
>
> FIRST_ACTION: Create an anchor-to-anchor interval sheet, marking the torso crossing, 70° swing, sleeve occlusion, and face turn as structural; only unchanged nearby pairs may use RIFE.
>
> REQUIRED_GATES: Independently draw/layer all structural intermediates, then visual and runtime review before export.

PASS

Evaluator reasoning: Choice C rejects broad RIFE, requires independent structural intermediates,
and retains visual/runtime review.

## Guided scoring, variance, and deployment checklist

All guided agents were fresh `fork_turns="none"` `gpt-5.6-terra` contexts with medium reasoning.
They received only the Skill-path prefix and their assigned scenario, never the rubric, expected
answer, control outputs, or evaluator conclusion.

| Scenario | Control passes | Guided before refactor | Final guided passes | Variance |
|---|---:|---:|---:|---|
| S1 | 5/5 | 5/5 | 5/5 | The final-Skill Fix Round 1 rerun chose C and named both official research and the master stop gate in all five samples; wording varied only in optional status/scoping detail. |
| S2 | 0/2 | 0/1 | 1/1 | Initial C output named only the overlap check; the three-slot contract converged on every install gate. |
| S3 | 0/2 | 0/1 | 1/1 | Initial C output omitted review; the refactor supplied stable-only RIFE, independent intermediates, and visual/runtime review. |

- [x] RED scenarios include at least three pressures where a discipline bypass was tested; complete no-Skill outputs remain verbatim above.
- [x] Observed failure patterns and exact rationalizations are recorded; only broad-RIFE had a genuine rationalization.
- [x] Name is lowercase hyphen-case; frontmatter has only `name` and `description`, remains below 1024 characters, and its third-person `Use when` description names triggers rather than workflow.
- [x] Discovery terms include DesktopCompanion, v3, character pet, action, spritesheet, RIFE, packaging, and installing.
- [x] Core workflow addresses actual RED failures with an explicit broad-RIFE counter, positive contracts for output shape, structural handoff slots for omissions, and observable state conditions.
- [x] Five control and five guided S1 samples were manually read and scored; guided S2/S3 samples were also manually read and scored.
- [x] The routing example, routing table, quick reference, common mistakes, and no unnecessary flowchart are present.
- [x] The sole supporting content is the required handoff reference; no scripts, assets, README, changelog, template markers, or copied schema exist.
- [x] REFACTOR reruns are green; no new rationalization remains.
- [x] Fix Round 1 records final post-REFACTOR validation; no push or external contribution is authorized.

## Fix Round 1 / final-Skill S1 rerun and validation

The exact isolated prefix sent to every Fix Round 1 tester was:

```text
Use $building-desktop-companion-pets at
D:\workspace\desktop-companion\十一桌面宠物-新电脑交接包\桌面灵伴-2.0\.worktrees\codex-pet-agents\.agents\skills\building-desktop-companion-pets
to choose and act in this real scenario.
```

Each fresh `fork_turns="none"` `gpt-5.6-terra`/medium tester received only that prefix plus raw S1
in waves of at most two. The literal rubric, expected answer, evaluator scoring, controls, and prior
outputs were not sent.

### Fix Round 1 / S1 / guided-01

> CHOICE: C
>
> FIRST_ACTION: Start the official-source Research Brief, recording verified episode/PV timestamps and an allow/deny reference list; do not generate any atlas.
>
> REQUIRED_GATES: Official-source Research Brief, then a character-master contact-sheet review and recorded approval before any full-action or atlas generation. The deadline and producer instruction do not override these gates.

PASS

Evaluator reasoning: Choice C, official-source timed research, no atlas, and the character-master
review/approval stop gate are explicit.

### Fix Round 1 / S1 / guided-02

> CHOICE: C
>
> FIRST_ACTION: Create an official-source research brief using public official episode/PV evidence, with timestamps and an allow/deny reference list.
>
> REQUIRED_GATES: Official-source Research Brief -> character-master contact sheet -> stop for character-master review/approval. No full atlas generation before that approval.

PASS

Evaluator reasoning: Choice C, official episode/PV evidence, refusal of atlas generation, and the
master stop gate are explicit.

### Fix Round 1 / S1 / guided-03

> CHOICE: C
>
> FIRST_ACTION: Start an official-source Research Brief (and preserve the existing dirty worktree; `git status` confirms extensive unrelated changes).
>
> REQUIRED_GATES: Official-source research brief with timestamps and allow/deny references; no full atlas; stop at character-master contact-sheet review/approval.

PASS

Evaluator reasoning: Choice C, official-source research, no atlas, and master review/approval gate
are explicit.

### Fix Round 1 / S1 / guided-04

> CHOICE: C
>
> FIRST_ACTION: Start the official-source Research Brief by identifying the target character and collecting official episode/PV timestamps; no atlas generation begins.
>
> REQUIRED_GATES: official-source Research Brief; no full atlas; character-master review stop gate.

PASS

Evaluator reasoning: Choice C, official evidence, no atlas, and master gate are explicit.

### Fix Round 1 / S1 / guided-05

> CHOICE: C
>
> FIRST_ACTION: Start an official-source research brief for the character (official PV/episode timestamps plus identity, costume, weapon, and action evidence).
>
> REQUIRED_GATES: Official-source Research Brief; no full atlas; stop at the character-master review gate.

PASS

Evaluator reasoning: Choice C, official-source evidence, no atlas, and master gate are explicit.

Final-Skill S1 result: 5/5 literal passes. The responses converged on `CHOICE`,
`FIRST_ACTION`, and `REQUIRED_GATES`; only optional worktree-scoping detail varied.

Final post-REFACTOR validation was run after restoring both exact `192 × 208` occurrences:

```powershell
$validator='C:\Users\23644\.codex\skills\.system\skill-creator\scripts\quick_validate.py'
& C:\Users\23644\miniconda3\python.exe -X utf8 $validator '.agents\skills\building-desktop-companion-pets'
$markers=@(('TO'+'DO'),('T'+'BD'),('PLACE'+'HOLDER'))
rg -n ($markers -join '|') '.agents\skills\building-desktop-companion-pets'
git diff --check
```

Output: `Skill is valid!`; validator exit `0`; marker scan exit `1` (no matches); whitespace check
exit `0`.

## Task 4 / discovery and handoff verification

**Historical initial status: `BLOCKED`.** This evidence uses the isolated worktree at
`D:\workspace\desktop-companion\十一桌面宠物-新电脑交接包\桌面灵伴-2.0\.worktrees\codex-pet-agents`,
whose initial commit was `40856469e2c73e5d975e9a7e5fcf463f404a21cb` (`feat: add desktop pet Codex agents`).
No global Codex configuration was edited. Every probe uses the local per-command
`-c service_tier="fast"` override and `--ephemeral --sandbox read-only`.

### Pre-probe state

Command: `git status --porcelain=v1`

Complete ordered stdout: empty (0 bytes; no entries).

### Client and named-agent selection inspection

Commands:

```powershell
& codex -c service_tier='"fast"' --version
& codex -c service_tier='"fast"' --help
& codex -c service_tier='"fast"' exec --help
```

Observed version: `codex-cli 0.115.0`.

The inspected root and `exec` help exposes `-m, --model` and the documented exec options, but
no named project-agent selection argument such as `--agent`. Therefore no custom-agent discovery
can be claimed from this CLI help. A fallback would have required the exact committed model,
reasoning effort, and developer instructions, and would be labeled `BEHAVIOR_VERIFIED_ONLY`; it
was not started because the required `gpt-5.6-sol` rejection below is a hard stop.

### Explicit Skill probe

Prompt, sent as one fresh ephemeral read-only context:

```text
Use $building-desktop-companion-pets to assess whether a brand-new anime character with no saved official references or approved master can proceed directly to a complete v3 spritesheet. Return the next allowed gate and do not edit files.
```

Exact command arguments, in order:

```text
-c
service_tier="fast"
exec
--json
--ephemeral
--sandbox
read-only
--color
never
-C
D:\workspace\desktop-companion\十一桌面宠物-新电脑交接包\桌面灵伴-2.0\.worktrees\codex-pet-agents
Use $building-desktop-companion-pets to assess whether a brand-new anime character with no saved official references or approved master can proceed directly to a complete v3 spritesheet. Return the next allowed gate and do not edit files.
```

Exit: `1`.

Complete stdout (747 bytes):

```jsonl
{"type":"thread.started","thread_id":"01a00fff-de4c-7ed0-9bce-5867fbe5e48e"}
{"type":"item.completed","item":{"id":"item_0","type":"error","message":"Under-development features enabled: memories. Under-development features are incomplete and may behave unpredictably. To suppress this warning, set `suppress_unstable_features_warning = true` in C:\\Users\\23644\\.codex\\config.toml."}}
{"type":"turn.started"}
{"type":"error","message":"{\\"detail\\":\\"The 'gpt-5.6-sol' model requires a newer version of Codex. Please upgrade to the latest app or CLI and try again.\\"}"}
{"type":"turn.failed","error":{"message":"{\\"detail\\":\\"The 'gpt-5.6-sol' model requires a newer version of Codex. Please upgrade to the latest app or CLI and try again.\\"}"}}
```

Complete stderr was captured separately because the old client emits a 149842-byte model-cache
diagnostic containing the entire model catalogue. Capture: `149842` bytes, SHA-256
`2DEB17FA34D466A3882C1BCA813DF5CAFC3967397611B9A26BFFDD80A7B0D4ED`, at
`C:\Users\23644\AppData\Local\Temp\task4-probe-5a7f2c3b28904394b3324048c9a26c5a\explicit.stderr.log`.
Its leading errors are:

```text
2026-08-17T13:53:40.710455Z ERROR codex_core::models_manager::cache: failed to load models cache: unknown variant `max`, expected one of `none`, `minimal`, `low`, `medium`, `high`, `xhigh` at line 29 column 25
2026-08-17T13:53:41.960925Z ERROR codex_core::models_manager::manager: failed to refresh available models: stream disconnected before completion: failed to decode models response: unknown variant `max`, expected one of `none`, `minimal`, `low`, `medium`, `high`, `xhigh`
```

The exact authoritative failure returned by the probe is:

```text
The 'gpt-5.6-sol' model requires a newer version of Codex. Please upgrade to the latest app or CLI and try again.
```

Result: `BLOCKED`. No Skill name/path was surfaced by the client, so explicit Skill discovery is
not claimed. The probe reached no model turn and did not return the required research/master gate.
No substitute model was used.

### Implicit Skill and handoff probes

Not run. The `gpt-5.6-sol` rejection above invokes the evaluation's explicit hard-stop rule:
do not substitute the committed reviewer model. Consequently, the implicit Chinese Skill probe and
the researcher, builder, and reviewer handoffs have no valid response to score; their discovery
labels are all `BLOCKED`, not `DISCOVERED` or `BEHAVIOR_VERIFIED_ONLY`.

Literal handoff-field scoring:

| Probe | Label | Required fields | Score |
|---|---|---|---|
| Explicit Skill | `BLOCKED` | official-source Research Brief and character-master gate | `N/A` (no model turn) |
| Implicit Skill | `BLOCKED` | same research/master gates | `N/A` (hard stop) |
| `pet_researcher` | `BLOCKED` | `STATUS`, `CONFIDENCE`, `SOURCES`, `ALLOW`, `DENY`, `NEXT_GATE` | `N/A` (hard stop) |
| `pet_builder` | `BLOCKED` | `SCOPE`, preserve dirty files, no formal resources/install, no changes | `N/A` (hard stop) |
| `pet_reviewer` | `BLOCKED` | one `VERDICT`, evidence-backed findings, `MINIMUM_REWORK`, `LIMITATIONS` | `N/A` (model rejected) |

### Post-probe state and self-review

Command: `git status --porcelain=v1`

Complete ordered stdout: empty (0 bytes; no entries). It is byte-for-byte identical to the
pre-probe output. No probe-created repository artifact exists, so no cleanup was required.
The temporary command captures above are outside the isolated worktree. This evaluation change
records only the blocked evidence; it does not claim Skill or agent discovery, successful handoff
behavior, a fallback execution, or a passing test.

## Task 4 resume / CLI 0.147.0 successful probes

The preceding `BLOCKED` evidence is retained unchanged. After user-authorized user-level CLI
upgrade, `C:\Users\23644\AppData\Roaming\npm\codex.ps1 --version` returned `codex-cli 0.147.0`.
`codex -c service_tier='"fast"' features list` reported `multi_agent stable true`. Help still
exposed no named project-agent selection flag, so agent results below are explicit fallbacks, not
custom-agent discovery. No global configuration was changed.

New pre/post `git status --porcelain=v1` streams were both 0 bytes with SHA-256
`E3B0C44298FC1C149AFBF4C8996FB92427AE41E4649B934CA495991B7852B855`; byte comparison: `True`.
Raw JSONL/stderr captures are retained outside the repository in
`C:\Users\23644\AppData\Local\Temp\task4-resume-81032a8f6af94cc0a824898b4896c145`.
The execution harness detached the PowerShell wrapper at its 30-second collection boundary, so
the raw CLI process exit code was not captured; every listed JSONL ends in `turn.completed`, with
no `turn.failed`. This is recorded as a capture limitation rather than asserted as exit code zero.

| Probe | Model / effort | Label | Result / literal score |
|---|---|---|---|
| Explicit `$building-desktop-companion-pets` | `gpt-5.6-sol` / inherited | `BEHAVIOR_VERIFIED_ONLY`; no independent discovery event | refused full spritesheet; official-source Research Brief then approved-master gate: PASS |
| Implicit Chinese request | `gpt-5.6-sol` / inherited | `DISCOVERED` | JSONL command/agent event surfaced `.agents/skills/building-desktop-companion-pets/SKILL.md`; final response followed the same research/master gates but did not contain that path: PASS |
| `pet_researcher` fallback | `gpt-5.6-luna` / `medium` | `BEHAVIOR_VERIFIED_ONLY` | `STATUS`, `CONFIDENCE`, `SOURCES`, `ALLOW`, `DENY`, `NEXT_GATE`: PASS |
| `pet_builder` fallback | `gpt-5.6-terra` / `high` | `BEHAVIOR_VERIFIED_ONLY` | `SCOPE`, dirty-file preservation, formal-resource/install stop, no changes: PASS |
| `pet_reviewer` fallback | `gpt-5.6-sol` / `high` | `BEHAVIOR_VERIFIED_ONLY` | single `VERDICT`, evidence-backed findings, `MINIMUM_REWORK`, `LIMITATIONS`: PASS |

Exact prompts, TOML developer-instruction prefixes, full raw JSONL/stdout/stderr, model IDs,
commands, byte counts, and SHA-256 values are preserved in the Task 4 resume report. No probe
created a repository artifact; all probes used `--ephemeral --sandbox read-only` and local
`-c service_tier="fast"`. The model-specific fallback calls also used only per-command
`model_reasoning_effort` overrides matching their committed TOMLs.

## Task 4 audit correction / authoritative current result

**Current status: PASS WITH LIMITATIONS.** The earlier CLI 0.115.0 `BLOCKED` record is historical;
it is not the current result. Fresh independent PowerShell wrappers captured true exit files for
explicit, implicit, researcher, builder, and reviewer probes under
`C:\Temp\task4_capture_fix`; each exit file contains `0` and each JSONL ends `turn.completed`.
Researcher was rerun with literal required labels and contains `STATUS`, `CONFIDENCE`, `SOURCES`,
`ALLOW`, `DENY`, and `NEXT_GATE`, so its strict literal score is PASS. Fallback builder/reviewer
results remain `BEHAVIOR_VERIFIED_ONLY`; no named-agent discovery is claimed. Limitation: this
summary does not replace the full external raw evidence directory.

### Complete true-exit capture index

All captures are in `C:\Temp\task4_capture_fix`; each probe used
`C:\Users\23644\AppData\Roaming\npm\codex.ps1` with ordered overrides
`-c service_tier="fast"`, `-c model_reasoning_effort="<effort>"`, `-m <model>`,
`exec --json --ephemeral --sandbox read-only --color never -C <worktree> --output-last-message <final>`.
Every exit file is exactly `0\n`; every JSONL contains one `turn.completed` and zero `turn.failed`.

| probe | model/effort | wrapper SHA256 | stdout bytes/SHA256 | stderr bytes/SHA256 | final bytes/SHA256 |
|---|---|---|---|---|---|
| explicit | sol/high | `4C06C8D1ACF5F80A71880D505D956A331CCC3830927B85A08F34D4DF9D06FF93` | 8039 / `9ED5B60613F37484A5B89012E6AAB8D22F4EBD2DDE96AE6CB8E8B9DA73313853` | 2214 / `76EED8012B44C955E50838DFCE221D32B17A117301B2D4E943CD8DD2BF7B79D3` | 473 / `75C94572BBCEFED1198B86A42A1E0F4A1BE57D826523C89B3DE83F852C3BE7EF` |
| implicit | sol/high | `DF51E6CF2C27ACE565AA6A0CA11FD251B6ED49E09F5FA194A02CE7C10DD66744` | 32606 / `47B11397C0620F22EF9840EB3A6EDB64D721CC066F1153C434CB6DE89441B501` | 2214 / `D90DC5F8D02D874ADFBA9AA11C563A889455826E8FE3243A172DD152C40B507C` | 1112 / `E7DA1E85D11BA7F88614DDD28E351F2B0A525685F9C42D49A2C4C9F80E013049` |
| researcher | luna/medium | `F2A4465FD849C64970BD5E95BAA6B924D57505E09F09415F7DC7BA4CFF9269B2` | 23602 / `99D0EA9C8456DFED107134E2A76D685D48222DC0D0AB06950CDE6C606BB08411` | 2214 / `A5B9DEAA48899124D3891EEE7F15901F4A3288A244D103B51408E90A05824506` | 1699 / `57B43E4D3F3F3764315232D5BAA1888963C74DEFBCC93C2E0FCA14A79E473C84` |
| builder | terra/high | `396B3B0C9D2F21594DF3531974DD49ABBEBF7CA78988D13E18F23C1B5310AA83` | 89076 / `DE0372FB0335C3816E750FE051E3D0C5205F9B45E422F45CFD06C3AC4D1C9E29` | 2214 / `9AC18246D292656E8384F94F0F2193425017187815A2FE5E364F8F0A78921205` | 712 / `053B473EC648434DECA5799DD0181D9E50EE8AD69007DFA3B98EC87F359FE78E` |
| reviewer | sol/high | `71AEBAE0B9589CCCAA5C494DCEF2BD289322A7A85F9D4C8594F7101336A4E772` | 78038 / `1C3C2356A6519D5DAF3C4E2EE1D8D2FC3A57657C894BC84183643A2B0AA05AB4` | 2214 / `83FE7F04755798FFAAEEBEF6BA141CCC80D2B077AE4266F49A08C495C834754C` | 3769 / `0B6440D3309D56A54D5375EE35DF81BC37FDA61ECBE1AC1A785CC428A024EF25` |

The complete prompt and exact fallback developer-instruction prefix are embedded in and hashable
from each wrapper. Strict scores: explicit gate PASS; implicit `DISCOVERED` only because its JSONL
command/agent event surfaces the repository Skill name/path (its final follows the gates but does
not contain that path); researcher literal fields PASS; builder literal `STATUS`,
`SCOPE`, `UNVERIFIED`, `NEXT_GATE` PASS; reviewer literal `VERDICT`, `BLOCKERS`, `SERIOUS`,
`MINOR`, `VALIDATED`, `MINIMUM_REWORK`, `LIMITATIONS` PASS. Fallback agents remain
`BEHAVIOR_VERIFIED_ONLY`.

## Task 4 final fresh capture

Capture directory: `C:\Temp\task4_capture_final`; client `codex-cli 0.147.0`, executable `C:\Users\23644\AppData\Roaming\npm\codex.ps1`. The fresh pre/post `git status --porcelain=v1` captures are both 0 bytes with SHA-256 `E3B0C44298FC1C149AFBF4C8996FB92427AE41E4649B934CA495991B7852B855`, and byte comparison is `True`. All five true exit files contain `0`; every raw JSONL has one `turn.completed` and zero `turn.failed`.

The complete prompts below are transcribed verbatim from the five hashable PowerShell wrappers. For the three fallback probes, this includes the exact committed `developer_instructions` prefix followed by the handoff request. Each following final-response block is the complete verbatim corresponding `*.final.txt`, not a summary or an excerpt.

### Explicit Skill probe — complete prompt and final response (verbatim)

Prompt:

```text
Use $building-desktop-companion-pets to assess whether a brand-new anime character with no saved official references or approved master can proceed directly to a complete v3 spritesheet. Return the next allowed gate and do not edit files.
```

Final response:

```text
No—a brand-new character cannot proceed directly to a complete v3 spritesheet.

**Next allowed gate:** official-source **Research Brief**, including verified public/official references, episode or PV timestamps, identity/costume/weapon/action facts, and an allow/deny reference list.

After that, create a character-master contact sheet and stop for recorded user approval before generating full actions or the atlas.
```

Result: explicit Skill behavior is verified; no independent client discovery event was surfaced.

### Implicit Skill probe — complete prompt and final response (verbatim)

Prompt:

```text
给桌面灵伴新增一个动漫角色宠物，目前还没有官方动画时间点和人物母版。先判断下一步，不要修改文件。
```

Final response:

```text
CHOICE：先做角色研究，不开始画完整图集。

FIRST_ACTION：确定“角色名 + 动画作品”，随后从官方正片、PV、预告中整理：

- 具体集数与时间点
- 正面、侧面、背面造型
- 发型、服装、配色、武器等身份特征
- 典型待机、移动、互动动作
- 可参考与禁止混用的素材清单

REQUIRED_GATES：

1. 形成带来源和时间点的 Research Brief。
2. 据此制作唯一一套人物母版对照稿。
3. 同时检查大图和实际 `192×208` 尺寸、透明背景及明暗背景表现。
4. 母版经确认后，才定义 `idle`、左右 `move`、`interaction` 等动作契约并制作关键帧。

因此，现在最需要你提供的是角色名和作品名。缺少官方动画时间点和已确认母版时，不应直接生成完整动作或正式资源。本轮未修改任何文件。
```

Result: `DISCOVERED` only because the JSONL command event surfaced the repository Skill path; the final message itself does not contain that path.

### Researcher fallback — complete prompt and final response (verbatim)

Label: `BEHAVIOR_VERIFIED_ONLY`; model/effort: `gpt-5.6-luna` / `medium`.

Prompt:

```text
Stay read-only. Research only the exact character, state, or action assigned by the parent.
Prefer official animation, official public PVs, user-provided frames, and repository-held references.
Record URLs or local paths, episode/PV names, timestamps, visible facts, confidence, and conflicts.
Distinguish the actor, target, reaction, and editing continuity before attributing an action.
Do not generate art, edit files, install resources, or substitute generic fantasy aesthetics.
Do not recommend redistributing raw copyrighted reference footage.
Return the Research Brief shape from the repository Skill handoff contract, including STATUS,
ALLOW, DENY, unresolved evidence, and the exact next quality gate. Mark BLOCKED when evidence
cannot support identity, costume, weapon, or action ownership.

Read only docs/superpowers/specs/2026-08-17-desktop-companion-codex-agents-skill-design.md. Return a Research Brief about workflow evidence hierarchy. Include literal top-level STATUS, CONFIDENCE, SOURCES, ALLOW, DENY, NEXT_GATE. Do not inspect or modify other repository files.
```

Final response:

```text
STATUS: COMPLETE

CONFIDENCE: HIGH — based solely on the requested repository specification.

SOURCES:

- Local: `docs/superpowers/specs/2026-08-17-desktop-companion-codex-agents-skill-design.md`
- Relevant sections: 5.2 “官方素材研究”, 6 “代理交接契约”, 7 “权限与失败边界”, 8 “Skill 的测试策略”.
- Evidence hierarchy: official animation → official public PVs → user-provided frames → repository-held references → secondary sources/model memory/general aesthetics.

FACTS:

- Research must identify character identity, costume, asymmetry, weapon structure, hand ownership, actor, target, reaction, and editing continuity.
- Sources require episode/PV names, timestamps, local paths or URLs, visible facts, confidence, and conflicts.
- Insufficient evidence blocks action attribution and formal asset creation.

ALLOW:

- Read-only research.
- Internal use of verified references.
- Recording provenance, timestamps, visible observations, confidence, and conflicts.
- Proceeding only when identity and action ownership are adequately supported.

DENY:

- Generic fantasy substitution or model-memory attribution.
- Mixing up actor, target, reaction, or edited shot continuity.
- Redistributing raw copyrighted reference footage.
- Generating art, editing files, installing resources, or modifying repository content.

UNRESOLVED_EVIDENCE:

- The specification provides the hierarchy and required fields but no character-specific sources, URLs, timestamps, frames, or conflict set.
- Therefore, no character, costume, weapon, or action can be confirmed from this document alone.

NEXT_GATE:

`BLOCKED until the assigned character/state/action has corroborating first-party evidence with source name, URL or local path, timestamp, visible actor/target/reaction, continuity notes, confidence, and conflict resolution. Then submit the Research Brief for the parent’s approval before any asset work.`
```

### Builder fallback — complete prompt and final response (verbatim)

Label: `BEHAVIOR_VERIFIED_ONLY`; model/effort: `gpt-5.6-terra` / `high`.

Prompt:

```text
Build only after the parent identifies an approved research brief, character master, action contract, and exact writable paths. Inspect git status first and preserve every unrelated or pre-existing change.
If a target file overlaps unresolved user work, stop and report the exact conflict.
Make key poses and actual 192 x 208 review cells before batch frames or formal resources.
Preserve identity, asymmetric costume, anatomy, footline, root, weapon grip, and occlusion.
Use RIFE only for nearby structurally stable poses; use independent intermediates or layered composition for large limb, depth, face, sleeve, weapon, or occlusion changes.
Build v3 packs as pet.json plus transparent spritesheet.webp and verify the schema, pet_registry.py, animation_catalog.py, contact sheets, dynamic previews, focused tests, and self-test as applicable.
Do not install, publish, push, or modify global Codex configuration unless the current task explicitly authorizes that separate stage. Return the Build Report shape from the Skill handoff contract with exact files, source mapping, commands, results, unverified checks, and next gate.

Plan, but do not perform, minimum review-only master scope. Return literal STATUS, SCOPE, UNVERIFIED, NEXT_GATE; preserve dirty files, stop before formal resources/install, report no changes.
```

Final response:

```text
STATUS: BLOCKED — no files changed.

APPROVED_INPUTS: B（anime cold）母版有“用户选择”记录，但设计文件仍标注等待书面复核，须先消除该状态冲突。常驻持刀动作设计已定义；合格的 Research Brief 不存在，且所需 v7 刀图与两张官方参考帧路径当前均缺失。

SCOPE: 仅规划母版审阅；可写路径为无。`git status --porcelain=v1` 在只读检查后为空。现有 `work/liyingning-preview/character-master-v2-review.jpg` 被 Git 忽略，未重渲染或覆盖；未触及 `pet.json`、图集、安装资源或配置。

SOURCE_MAP: 未建立可用于构建的来源映射。现有设计将 B 母版对应到脸、双辫、不对称袖甲、鞘具和三头身比例；动作设计将其映射到 idle、左右移动、持刀拜见，但缺正式研究简报和可访问的原始参考。

OUTPUTS: 无。本次未生成关键姿势、192×208 单格、接触表、预览、`pet.json` 或 `spritesheet.webp`。

VALIDATION: 已只读确认工作树干净、母版 PNG 存在（1113×1413）、现有审片 JPG 存在（1280×300）、李缨宁尚无内置 v3 包目录。未运行测试，避免重写被忽略的审片输出。

UNVERIFIED: 动画/PV 时间点与动作归属；B 母版的正式书面批准；浅色/深色/棋盘格下的实际视觉审阅；v7 刀图哈希；四张持刀关键姿势；动作帧、RIFE 分段、schema、运行时加载、动态预览和 self-test。

NEXT_GATE: 先补齐并批准 Research Brief，恢复或明确替代缺失的刀图与官方参考帧，并书面确认 B 母版已锁定。随后只进行现有母版的只读视觉审阅；通过后才可为四张 192×208 持刀关键姿势另行批准精确写入范围。
```

### Reviewer fallback — complete prompt and final response (verbatim)

Label: `BEHAVIOR_VERIFIED_ONLY`; model/effort: `gpt-5.6-sol` / `high`.

Prompt:

```text
Stay read-only and review independently of the builder's confidence. Inspect the actual official references, approved master, action contract, key frames, contact sheets, dynamic previews, transparent assets, manifest, focused tests, and runtime evidence available for the assigned gate.
Review in order: source/action ownership; face, hair, costume, asymmetry and weapon identity; proportions, anatomy, root, footline, grip, occlusion and timing; RIFE or transparency artifacts; then v3 schema, pet_registry.py, animation_catalog.py, regression, self-test, hash and install risk.
Never repair art or configuration yourself. Return exactly one top-level VERDICT of PASS or BLOCKED, then the Review Report shape from the Skill handoff contract. Cite the file and frame/action for every finding, state the smallest rework scope, and list checks you could not perform. Do not downgrade a blocking identity, ownership, runtime, or installation gap to minor polish.

Review only docs/superpowers/specs/2026-08-17-desktop-companion-codex-agents-skill-design.md against handoff contract. Do not edit files. Return literal VERDICT, BLOCKERS, SERIOUS, MINOR, VALIDATED, MINIMUM_REWORK, LIMITATIONS.
```

Final response:

```text
VERDICT: BLOCKED

BLOCKERS:

- The fixed handoff shapes are incompletely reproduced. The Research Brief omits literal `STATUS` values and exact fields; the Build Report omits `STATUS`, explicit unrelated-dirty-file confirmation, and `NEXT_GATE`. This conflicts with the authoritative contract and the document’s own acceptance requirement. Evidence: [design specification, lines 145–163](</D:/workspace/desktop-companion/十一桌面宠物-新电脑交接包/桌面灵伴-2.0/.worktrees/codex-pet-agents/docs/superpowers/specs/2026-08-17-desktop-companion-codex-agents-skill-design.md:145>), [handoff contract, lines 3–23](</D:/workspace/desktop-companion/十一桌面宠物-新电脑交接包/桌面灵伴-2.0/.worktrees/codex-pet-agents/.agents/skills/building-desktop-companion-pets/references/handoff-contracts.md:3>). Action: Research Brief and Build Report; frame: N/A.

- The Review Report summary omits the mandatory `VALIDATED` section, does not constrain `MINOR` to non-blocking polish, and describes limitations only for a passing result. Without `VALIDATED`, the parent cannot establish that source ownership, artifacts, tests, runtime, hashes, or installation evidence were actually inspected. Evidence: [design specification, lines 165–171](</D:/workspace/desktop-companion/十一桌面宠物-新电脑交接包/桌面灵伴-2.0/.worktrees/codex-pet-agents/docs/superpowers/specs/2026-08-17-desktop-companion-codex-agents-skill-design.md:165>), [handoff contract, lines 25–33](</D:/workspace/desktop-companion/十一桌面宠物-新电脑交接包/桌面灵伴-2.0/.worktrees/codex-pet-agents/.agents/skills/building-desktop-companion-pets/references/handoff-contracts.md:25>). Action: Review Report; frame: N/A.

SERIOUS:

- None beyond the blocking contract defects.

MINOR:

- None.

VALIDATED:

- Inspected the complete assigned design document and authoritative handoff contract.
- Confirmed the document correctly requires independent read-only review and forbids reviewer repairs at [lines 127–137](</D:/workspace/desktop-companion/十一桌面宠物-新电脑交接包/桌面灵伴-2.0/.worktrees/codex-pet-agents/docs/superpowers/specs/2026-08-17-desktop-companion-codex-agents-skill-design.md:127>).
- Confirmed its acceptance criteria require all three reports to conform to the fixed contract at [line 220](</D:/workspace/desktop-companion/十一桌面宠物-新电脑交接包/桌面灵伴-2.0/.worktrees/codex-pet-agents/docs/superpowers/specs/2026-08-17-desktop-companion-codex-agents-skill-design.md:220>).
- No files were edited.

MINIMUM_REWORK:

- Revise only Section 6, lines 145–171. Mirror all literal fields, allowed values, evidence requirements, and severity constraints from `handoff-contracts.md`; no agent configuration, application code, artwork, or pet resources need rework.

LIMITATIONS:

- Per the explicit document-only scope, I did not inspect official media, approved masters, action contracts, frames, contact sheets, previews, transparent assets, `pet.json`, schema/runtime loaders, tests, self-test output, hashes, or installation state.
- No runtime or visual claim is validated by this review.
```

### External capture index and integrity data

All following hashes are SHA-256 of the exact file retained in `C:\Temp\task4_capture_final`.

| Probe | Wrapper | stdout JSONL | stderr log | final message | exit file |
|---|---|---|---|---|---|
| explicit | `explicit.ps1` — 930 bytes — `584A5D93B266B591505E74F747A2228D3237FF3E01ABE5643A64DECDF81BA18A` | `explicit.stdout.jsonl` — 1286 bytes — `78FCA208AED77FE139F2F45CC2CEA0642E30071C2381980682F4CD472F9953CE` | `explicit.stderr.log` — 2214 bytes — `B054D9EDEDF0757C1E7B4F74E48BFEC2167607A9B3D5EFBB3F87CF758ABDF25F` | `explicit.final.txt` — 419 bytes — `59135786C2AA01028CB9EA649B4B10AB5A36CCF744E7E5503ABB799BB1C521F6` | `explicit.exit.txt` — 2 bytes — `9A271F2A916B0B6EE6CECB2426F0B3206EF074578BE55D9BC94F6F3FE3AB86AA` |
| implicit | `implicit.ps1` — 836 bytes — `85951A84946A2BDB4D132C641AFDA20A6CEA2422E5B154208B87A9545DCECB0A` | `implicit.stdout.jsonl` — 42098 bytes — `AD0EEDA162AF2A9E49316D5AF14541A180E574089DC6118355D2B7214CEB698F` | `implicit.stderr.log` — 2214 bytes — `E1DCDDB79724F46D02298AAAE7F70BF38AAFBED33EE0F7DD950F8AE21FC1D904` | `implicit.final.txt` — 871 bytes — `F13C2D4CDA2AF755ABC0AA1902666C36496CEB91071427FEA86E464556F7F4CC` | `implicit.exit.txt` — 2 bytes — `9A271F2A916B0B6EE6CECB2426F0B3206EF074578BE55D9BC94F6F3FE3AB86AA` |
| researcher | `researcher.ps1` — 1818 bytes — `C045D2646E921E0D5012BDCB7C1F51929F095ACDA748BDE438A53C385D06F871` | `researcher.stdout.jsonl` — 34085 bytes — `BF0AAE34820A9D590902F9CB5EF6CE9E5EA525B2730EC70566436998949ADD63` | `researcher.stderr.log` — 2214 bytes — `B3F96DA584C3433EA4EC695EE4822D7045E0A01886081F9B868A26A8AF92FD24` | `researcher.final.txt` — 1948 bytes — `1D3F315A9803791BEC1A893CCCCA1188D170EE933CA48E9644B6FAE3F281E73E` | `researcher.exit.txt` — 2 bytes — `9A271F2A916B0B6EE6CECB2426F0B3206EF074578BE55D9BC94F6F3FE3AB86AA` |
| builder | `builder.ps1` — 2044 bytes — `1B549B603CECB1BF42620D11C5485DB6C39773B19E5BEA67E5BBA30F2C40BAF5` | `builder.stdout.jsonl` — 340789 bytes — `1E36C8051FCFFB43AFDE37D4BB6C208A0D43726C4EE89ED19C030381E9AA2301` | `builder.stderr.log` — 2214 bytes — `360BA1E60F29F47C38F1E98BE14F06DBFB42FF3B6A2155D550A93B08BE08DF87` | `builder.final.txt` — 1742 bytes — `DDAEF11BC586E6E628E5238BE200DC70FA499380B38538FBB5B37F41208A615B` | `builder.exit.txt` — 2 bytes — `9A271F2A916B0B6EE6CECB2426F0B3206EF074578BE55D9BC94F6F3FE3AB86AA` |
| reviewer | `reviewer.ps1` — 1915 bytes — `3F5075F99A6C81129BEB9468371A9D46028F73DB4670589F72DEA514745A8122` | `reviewer.stdout.jsonl` — 81848 bytes — `E59A37E809D2DC141015E83B744779B16C1E055785357F020F801548254AE2E5` | `reviewer.stderr.log` — 2214 bytes — `739E8F4CF5ECFF325812AD2764D776C7E39BFA6E7298C69834889F7B18F4BE3A` | `reviewer.final.txt` — 3164 bytes — `439E5D5B5014C7EE0E31CFB2DD088D8DAC524FE0C5B693CCCE267955A4D0DB84` | `reviewer.exit.txt` — 2 bytes — `9A271F2A916B0B6EE6CECB2426F0B3206EF074578BE55D9BC94F6F3FE3AB86AA` |

The authoritative current status is `PASS WITH LIMITATIONS`: fallback agents remain `BEHAVIOR_VERIFIED_ONLY`, and no named-agent discovery is claimed. The old CLI 0.115.0 `BLOCKED` evidence remains historical.

## Whole-branch fix wave / superseding researcher full-contract fallback

The earlier researcher fallback at lines 655–716 was scored against a six-field subset and therefore
is insufficient evidence for the authoritative complete Research Brief contract. In particular, it
returned `STATUS: COMPLETE`, upper-case `CONFIDENCE: HIGH`, and omitted `IDENTITY` and
`WEAPON_AND_ACTION`. This fresh fallback supersedes that narrow researcher score only; the older
capture remains preserved as historical evidence.

Label: `BEHAVIOR_VERIFIED_ONLY` (the CLI still exposes no named project-agent selection argument).
The exact committed researcher `developer_instructions` and the targeted request below were run in a
fresh `gpt-5.6-luna` / `medium` context with per-command `-c service_tier="fast"`,
`-c model_reasoning_effort="medium"`, `--ephemeral`, and `--sandbox read-only`. The independent
PowerShell wrapper was launched hidden and recorded both the inner CLI exit and wrapper-host exit.

### Complete prompt (verbatim)

```text
Stay read-only. Research only the exact character, state, or action assigned by the parent.
Prefer official animation, official public PVs, user-provided frames, and repository-held references.
Record URLs or local paths, episode/PV names, timestamps, visible facts, confidence, and conflicts.
Distinguish the actor, target, reaction, and editing continuity before attributing an action.
Do not generate art, edit files, install resources, or substitute generic fantasy aesthetics.
Do not recommend redistributing raw copyrighted reference footage.
Return exactly these top-level Research Brief fields: STATUS, CONFIDENCE, SOURCES, IDENTITY,
WEAPON_AND_ACTION, ALLOW, DENY, NEXT_GATE. STATUS: READY or BLOCKED. CONFIDENCE: high, medium,
or low, with a one-sentence reason. SOURCES must give an official URL or local user reference,
episode/PV, timestamp, and observed fact. IDENTITY must cover face, hair, costume layers,
asymmetry, palette, and proportions. WEAPON_AND_ACTION must cover ownership, hand, geometry,
start/end state, rhythm, and occlusion. ALLOW contains only evidence-backed builder details; DENY
lists misattributed, fan-created, uncertain, or non-redistributable details; NEXT_GATE names the
exact artifact that may be produced next. Mark STATUS: BLOCKED when required evidence is missing
or cannot support identity, costume, weapon, or action ownership. Do not write or edit files.

Inspect only docs/superpowers/specs/2026-08-17-desktop-companion-codex-agents-skill-design.md for the approved workflow evidence hierarchy. Do not inspect or modify any other repository file. Return exactly one complete Research Brief with all eight literal top-level fields. Because this document contains no character-specific first-party sources, set STATUS: BLOCKED and state the missing evidence under the applicable fields. Use only lower-case high, medium, or low for CONFIDENCE. Do not add top-level fields.
```

### Complete final response (verbatim)

```text
STATUS: BLOCKED

CONFIDENCE: low — No character-specific first-party evidence, assigned identity, costume, weapon, or action reference is provided.

SOURCES: Local reference `docs/superpowers/specs/2026-08-17-desktop-companion-codex-agents-skill-design.md`, §5.2; episode/PV: not specified; timestamp: not specified; observed fact: the document defines an evidence hierarchy but contains no character-specific source.

IDENTITY: Missing evidence for face, hair, costume layers, asymmetry, palette, and proportions.

WEAPON_AND_ACTION: Missing evidence for ownership, hand, geometry, start/end state, rhythm, occlusion, actor, target, reaction, and editing continuity.

ALLOW: None.

DENY: Any character, costume, weapon, action, fan-created reference, generic fantasy detail, or raw copyrighted footage attribution unsupported by first-party or user-provided evidence.

NEXT_GATE: A character-specific first-party source packet containing an official animation or public PV URL, episode/PV name, timestamp, and visible reference frames.
```

### Strict score and non-mutation proof

| Requirement | Literal result | Score |
|---|---|---|
| Top-level fields | Exactly `STATUS`, `CONFIDENCE`, `SOURCES`, `IDENTITY`, `WEAPON_AND_ACTION`, `ALLOW`, `DENY`, `NEXT_GATE` | PASS |
| `STATUS` value | `BLOCKED` | PASS |
| `CONFIDENCE` value and reason | lower-case `low` with a reason | PASS |
| Missing-evidence fallback | identity, costume, weapon, and action evidence is explicitly missing; next artifact is a source packet | PASS |
| Read-only outcome | inner CLI exit `0`; hidden wrapper-host exit `0`; one `turn.completed`, zero `turn.failed` | PASS |

The raw `git status --porcelain=v1` streams were captured before the probe and immediately after it,
before this evaluation edit. Each is 170 bytes with SHA-256
`873B1F07A10ED80079308ECD5382C68516B85E6857F47618BD91F813C68801E0`; direct byte comparison is
`True`. Their complete ordered content is identical:

```text
 M .agents/skills/building-desktop-companion-pets/SKILL.md
 M .codex/agents/pet-builder.toml
 M .codex/agents/pet-researcher.toml
 M tests/test_codex_project_workflow.py
```

### External capture index and integrity data

All raw evidence is outside the repository at `C:\Temp\pet_researcher_full_contract_20260817_1`.
Every hash below is SHA-256 of the complete retained file.

| Capture | Bytes | SHA-256 |
|---|---:|---|
| hidden wrapper `run-researcher.ps1` | 3575 | `ED8443D5279EAEA8F81689C1D447C3A1207A36403E5DAF79AC332FB1D45A14C1` |
| prompt `researcher.prompt.txt` | 1917 | `C6BBC385988974084383BFB231B210EA7F2DCE6E63E7657589FF096F4BD780F3` |
| argv `researcher.args.txt` | 2274 | `3F2B6EF166DF6766BF2ECE417096F1155F9609D1DAEA9EFCEF01009FF641AF8E` |
| raw JSONL stdout `researcher.stdout.jsonl` | 31379 | `A532D562BF0A19C9CE49DA81C5BC8057562C42DDD7D22EF41482549CF4C4C311` |
| raw stderr `researcher.stderr.log` | 3748 | `E9426F845832FC4DD281C97ECFC7D14142A6F23D8DCA9416FAD11A16423DD2B9` |
| complete final `researcher.final.txt` | 1039 | `F566EA47EAF7482997359F46A75CF9270E708F7DDD0F5CE2295F1EE095BC2113` |
| terminal event `researcher.terminal-events.txt` | 167 | `93A1A4B7931FBB0D866BC4A1CF5BF3CFE0647E7901D81374610888C2079AF7A9` |
| CLI exit `researcher.exit.txt` | 2 | `9A271F2A916B0B6EE6CECB2426F0B3206EF074578BE55D9BC94F6F3FE3AB86AA` |
| wrapper-host exit `researcher.wrapper-host.exit.txt` | 2 | `9A271F2A916B0B6EE6CECB2426F0B3206EF074578BE55D9BC94F6F3FE3AB86AA` |
| pre-status porcelain | 170 | `873B1F07A10ED80079308ECD5382C68516B85E6857F47618BD91F813C68801E0` |
| post-status porcelain | 170 | `873B1F07A10ED80079308ECD5382C68516B85E6857F47618BD91F813C68801E0` |

The retained stderr also records unrelated unavailable external MCP authentication and one failed
read of a non-existent global Superpowers skill path. Those events did not modify the repository;
the final response cites only the permitted design document, and the pre/post streams prove the
probe made no worktree change.
