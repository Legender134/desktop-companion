# DesktopCompanion Repository Flattening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `D:\workspace\desktop-companion` the DesktopCompanion Git and Codex project root without losing repository history, dirty work, untracked assets, or linked worktrees.

**Architecture:** Preserve the existing repository byte-for-byte in an external backup, then relocate its top-level entries to the already-selected Codex task root. Keep unrelated parent-level archives and media local-only via `.git/info/exclude`, archive the no-longer-needed `codex-skills` clone outside the project, repair linked-worktree pointers, and validate the relocated repository from the new root.

**Tech Stack:** Git for Windows, PowerShell 7, Robocopy, Python 3.12, pytest, Codex CLI 0.147+

**Spec:** Direct user instruction in the current Codex task: flatten the nested `桌面灵伴-2.0` repository into `D:\workspace\desktop-companion`, remove `codex-skills` from that root, and make the installed Codex project configuration apply there.

## Global Constraints

- Preserve `main` at `ba64ea05003308d41079963c2897403d47f8436d` and all configured remotes.
- Preserve the main worktree's 18 tracked modifications and 12,490 untracked files.
- Preserve all three linked worktrees, their branch heads, and their dirty/untracked state.
- Never overwrite a destination path; the only top-level collision is `tmp`, whose two trees have zero file or child-name collisions.
- Keep parent-level archives, video, keyframes, review media, and the legacy `ShiyiDesktopPet` repository unchanged and locally excluded from the relocated repository.
- Do not commit, fetch, pull, push, reset, clean, stash, prune, or rewrite history.
- Keep the external migration backup until the user explicitly authorizes its cleanup.

---

### Task 1: Create and verify the recoverable backup

**Files:**
- Create: `D:\workspace\desktop-companion-migration-backup-20260819\desktop-companion-repo-before-flatten\`
- Move after backup verification: `D:\workspace\desktop-companion\codex-skills\` to `D:\workspace\desktop-companion-migration-backup-20260819\codex-skills-archived\`

**Interfaces:**
- Consumes: the current nested repository and `codex-skills` clone.
- Produces: an external full-tree recovery copy and an archived skill-source clone.

- [ ] **Step 1: Copy the complete repository with metadata and without following junctions**

```powershell
robocopy $source $backup /E /COPY:DAT /DCOPY:DAT /R:3 /W:3 /XJ /FFT /MT:8
```

- [ ] **Step 2: Verify the copy has no remaining differences**

```powershell
robocopy $source $backup /L /E /COPY:DAT /DCOPY:DAT /R:3 /W:3 /XJ /FFT /NFL /NDL /NP
```

Expected: zero files to copy, zero mismatches, zero failures, and exit code `0`.

- [ ] **Step 3: Archive `codex-skills` outside the future project root**

```powershell
Move-Item -LiteralPath $skillsSource -Destination $skillsArchive
```

Expected: the archived clone retains commit `7ba380f8cfa55b7f6a85cca00ceb276bd43a904b` and its two local compatibility fixes.

### Task 2: Relocate the repository without overwriting parent files

**Files:**
- Move: every top-level entry under the nested repository except `tmp` to `D:\workspace\desktop-companion\`.
- Merge by non-colliding child moves: nested `tmp\*` into parent `tmp\`.
- Remove only after emptiness checks: nested `桌面灵伴-2.0\`.

**Interfaces:**
- Consumes: the verified backup and collision inventory.
- Produces: `.git`, `.codex`, source, tests, docs, tools, and all local work at the parent root.

- [ ] **Step 1: Re-resolve and validate source and destination absolute paths**

```powershell
$source = [System.IO.Path]::GetFullPath('D:\workspace\desktop-companion\十一桌面宠物-新电脑交接包\桌面灵伴-2.0')
$destination = [System.IO.Path]::GetFullPath('D:\workspace\desktop-companion')
```

Expected: `$source` is a strict descendant of `$destination`, and neither is a reparse point.

- [ ] **Step 2: Move non-colliding repository entries to the parent**

```powershell
Get-ChildItem -LiteralPath $source -Force |
    Where-Object Name -ne 'tmp' |
    ForEach-Object { Move-Item -LiteralPath $_.FullName -Destination (Join-Path $destination $_.Name) }
```

- [ ] **Step 3: Merge the two non-colliding `tmp` trees**

```powershell
Get-ChildItem -LiteralPath (Join-Path $source 'tmp') -Force |
    ForEach-Object { Move-Item -LiteralPath $_.FullName -Destination (Join-Path $destination 'tmp' $_.Name) }
```

- [ ] **Step 4: Remove only the now-empty nested repository directory**

Expected: both nested `tmp` and nested repository directories have zero children before non-recursive removal.

### Task 3: Repair worktrees and keep parent-only material local

**Files:**
- Modify locally: `D:\workspace\desktop-companion\.git\info\exclude`
- Repair: `.git\worktrees\*\gitdir` and `.worktrees\*\.git`

**Interfaces:**
- Consumes: the relocated `.git` directory and `.worktrees` directory.
- Produces: four usable worktrees at their new paths and a clean separation from parent-only material.

- [ ] **Step 1: Repair all linked worktree paths**

```powershell
git -C $destination worktree repair `
  "$destination\.worktrees\moonlit-chestnut-redesign" `
  "$destination\.worktrees\ziling-v4-high-detail"
```

- [ ] **Step 2: Add exact parent-only paths to `.git/info/exclude`**

Exclude the handoff wrapper, video material, keyframe bundle, legacy `ShiyiDesktopPet` repository, zip bundle, and review JPEG. Do not exclude `tmp`, because its existing 6,276 untracked repository files are user work that must remain visible.

- [ ] **Step 3: Compare every worktree's branch, HEAD, tracked changes, and untracked count with the recorded baseline**

Expected: all four worktrees match their pre-migration identities and dirty-state counts.

### Task 4: Align the project configuration contract

**Files:**
- Preserve: `D:\workspace\desktop-companion\.codex\config.toml`
- Preserve: `D:\workspace\desktop-companion\.codex\agents\*.toml`
- Modify: `D:\workspace\desktop-companion\tests\test_codex_project_workflow.py`

**Interfaces:**
- Consumes: the installed pet-studio configuration contract.
- Produces: a project workflow test that checks the current model, feature, and agent defaults without discarding the user's existing reasoning-effort updates.

- [ ] **Step 1: Run the focused workflow test and retain the known failure evidence**

```powershell
python -m pytest -q -p no:cacheprovider tests/test_codex_project_workflow.py
```

Expected before adjustment: one failure because the test still requires only `[agents]` and concurrency `3`.

- [ ] **Step 2: Update only the stale project-config expectation**

Expected values: `gpt-5.6-sol`, `xhigh`, `features.multi_agent = true`, agent concurrency `1`, default subagent `gpt-5.6-terra/max`, and `interrupt_message = true`.

- [ ] **Step 3: Re-run the focused test**

Expected: `5 passed`.

### Task 5: Verify the relocated repository and Codex project

**Files:**
- Verify only: repository, configuration, agents, skills, and offline toolchain.

**Interfaces:**
- Consumes: all prior tasks.
- Produces: evidence that the parent is now the sole DesktopCompanion project root.

- [ ] **Step 1: Verify repository identity**

Expected: `git rev-parse --show-toplevel` returns `D:/workspace/desktop-companion`; branch, HEAD, remotes, upstream divergence, and status are preserved.

- [ ] **Step 2: Verify Codex configuration and custom agents from the parent root**

Run `codex -C D:\workspace\desktop-companion doctor`, parse `.codex/config.toml` and all three agent TOMLs, and confirm the current model catalog includes Sol, Terra, and Luna.

- [ ] **Step 3: Verify the installed skills remain active**

Confirm the three global skill trees still hash-match their installed sources under `C:\Users\23644\.codex\skills` and appear in prompt input.

- [ ] **Step 4: Run the toolchain verifier**

```powershell
scripts\verify_pet_toolchain.ps1 `
  -ToolRoot 'D:\DesktopCompanion-pet-toolchain-offline-5da8c3cd' `
  -QtPython 'C:\Users\23644\AppData\Local\DesktopCompanionDev\qt-oracle-py312\Scripts\python.exe'
```

Expected: `PET TOOLCHAIN VERIFIED` and exit code `0`.

- [ ] **Step 5: Inventory local-only state**

Classify the external migration backup as `keep`, archived `codex-skills` as `archive`, all pre-existing dirty/untracked repository work as `keep`, and no item as a cleanup candidate without separate authorization.
