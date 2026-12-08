# BiRefNet_HR GPU Matting, Dual-Tier Cloud Packs & 3-Channel Release Runbook (v3.6.2+)

This runbook complements [SKILL.md](../SKILL.md) for:
1. Studio-grade **`BiRefNet_HR-matting` (2048×1152 FP16 GPU)** matting,
2. **Mandatory voice packs (`voice.json`)** and **Dual-Tier Cloud Packing** (Standard + 24 FPS HiDPI `rowStrips` HD),
3. **Hangzhou Cloud PetStore / HD-Packs publishing** (with v3.6.2+ client `.pack-receipt.json` auto-update & 1-click hot-reload), and
4. **3-Channel App Release** (Hangzhou CAS Delta + GitHub + Gitee, single-latest policy).

> **Security & General LLM Policy**:
> - Never hardcode or print SSH passwords, `COMPANION_ADMIN_PASSWORD`, or `GITEE_TOKEN` in scripts, logs, or committed files. Load secrets in-memory from environment variables or server config and clear them in `finally`.
> - Never pin general reasoning/coding/chat LLMs here; let the runtime choose general LLMs according to current quota. Specialized media/vision models (`GPT-Image 2.6`, Google Flow `Omni 1.2 Flash`, `BiRefNet_HR-matting`) remain explicitly specified below.

---

## 1. `BiRefNet_HR-matting` 2K GPU Matting Setup & Dual-Backdrop QA Rules

### Architecture
- `tools/pet_pipeline/matting.py` uses `model_name: birefnet-hr-matting` as the preferred studio matting backend.
- To keep PyTorch + CUDA isolated from the lightweight PySide6 app `.venv`, matting delegates frame inference over a persistent JSON-lines stdin/stdout pipe to `tools/pet_pipeline/_birefnet_gpu_worker.py` running inside an isolated GPU venv:
  - Default interpreter: `%USERPROFILE%\.venvs\pet-matting-gpu\Scripts\python.exe` (override with `PET_MATTING_GPU_PYTHON`).
  - Model weights: `ZhengPeng7/BiRefNet_HR-matting` (2048×1152 FP16 on CUDA), cached locally at `%USERPROFILE%\.cache\pet-matting-sota\birefnet_hr_matting`.
- Optical FX rescue (`rescue_optical_fx`, `rescue_detached_fx`, `luminous_glow_clean`, `glow_subject_mask`, `recover_luminous_trails`, `opaque_glow_regions`, `glow_only_regions`) runs on top of the neural alpha to preserve detached floating props, spell rings, lightning, petals, and comet trails while removing uniform gray backdrop contamination.

### Mandatory White + Dark Dual-Desktop Matting Gate
Inspect every rebuilt action's QA renders on **both** pure white (`#FFFFFF`) and dark (`#11151F`) backgrounds via `read_file`:
- **White desktop check**: catches white-dress / pale-silk translucency (background bleed through bright fabric) and dark gray halo/smudge around outer glow.
- **Dark desktop check**: catches trapped studio-gray pockets between hair strands, sleeves, ribbons, capes, and inner rings.
- **Opaque interior check**: verify interior skirt/body alpha is solid (`255`) with zero star/sparkle pinholes.
- Only when **both** white and dark composites pass visually should you proceed to packing and publishing.

---

## 2. Voice Pack Integration (`voice.json` + WAV) — Mandatory

Character voice packs are **mandatory** for every official pet (both Standard and 24fps HD packs). DesktopCompanion v3.6.1+ plays voice WAVs through an independent reusable `QSoundEffect` channel (avoiding Qt 6.11 Windows `QMediaPlayer` early cutoff on mono 48 kHz WAVs) with click-to-speak (`voice_on_click_enabled`) and parallel mixing with action SFX.

1. During **Stage 0**, sweep **all** official canon episodes featuring the character (regardless of view count) to inventory canon lines, exact timestamps, vocal tone, and verbatim subtitles in `character_dossier.md`.
2. Extract clean PCM WAV clips (`≤ 8 MiB` each) with vocal isolation / BGM removal, complete ear-QA approval (`passed_round1` or `passed_round2`), and record them in `work/voice-collection/library/voice_catalog.json`.
3. Import into source pet pack directories (`src/shiyi_desktop_pet/resources/pets/<pet_id>/`):
   ```powershell
   .\.venv\Scripts\python.exe tools\import_voice_library.py src\shiyi_desktop_pet\resources\pets\<pet_id>
   ```
   This validates every SHA-256, measures duration, writes `voice.json` + `voice_*.wav` atomically, and runs `load_voice_pack()` contract checks. *(Note: `import_voice_library.py` filters `voice_catalog.json` by `clip.pet_id == definition.pet_id`; when creating a separate high-definition variant of an existing character such as `nangongwan3d`, reuse the verified WAVs from `work/voice-collection/library/<character>/clean/`, remap `actions` to the new pet's action keys, and validate with `load_voice_pack()`.)*
4. `tools/build_hd_packs.py` automatically carries `voice.json` and all `voice_*.wav` files from the source pack into the 24 FPS sharded HD pack.

---

## 3. Dual-Tier Cloud Packing (Standard + 24 FPS HiDPI `rowStrips` HD)

Since v3.5.0, the Windows installer bundles **only `shiyi`** (`~24 MiB`). All other pets (`nangongwan`, `songyu`, `ziling`, and future pets) stay in `src/shiyi_desktop_pet/resources/pets/<pet_id>/` (excluded from wheel/PyInstaller via `pyproject.toml`) for regression tests and cloud pack generation.

### A. Build Standard Cloud Packs + Transparent Previews
```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
.\.venv\Scripts\python.exe tools\build_pet_store_packs.py --pets <pet_id> --output artifacts\pet-store
```
- Emits `<pet_id>-standard-v1.0.0.zip`, transparent 384px WebP preview (`previews/<pet_id>.webp`), and `catalog.json`.
- Validates extraction via `_safe_extract_pet_zip`, `PetRegistry`, and `AnimationCatalog.validate_atlases()`.
- Add `--upload --server "$env:COMPANION_ADMIN_URL"` (with `$env:COMPANION_ADMIN_PASSWORD` set) to publish directly through `/admin/api/pet-store`.

### B. Build 24 FPS + HiDPI `rowStrips` Sharded HD Packs
Register the pet profile in `HD_PROFILES` inside `tools/build_hd_packs.py` (`pixel_ratio: 1.5–2.0`, `target_frame_ms: 42`, `columns_per_row: 12–13`, `max_rows_per_atlas: 12`, `version: "2.0.0"`), then run:
```powershell
.\.venv\Scripts\python.exe tools\build_hd_packs.py <pet_id>
```
- Generates `pet_spec_hd24.yaml`, builds 24 FPS HiDPI atlases from 4K videos (`max_extract_height=1440`), slices multi-row atlases into fast per-row WebP strips (`rowStrips`, cutting cold-switch decode `< 40 ms` and peak RAM by `12×`), copies action audio & `voice.json` / `voice_*.wav`, and packages `artifacts/hd-packs/<pet_id>-hd-v2.0.0.zip` + `<pet_id>-hd.meta.json`.
- Use `--shard-existing` if `out/hd24` is already built and only strip-slicing + repacking is needed.

### C. Cloud Pack Publishing & Client Auto-Update (No App Release Needed!)
- Upload or atomically replace the ZIPs and update server manifests (the private deployment inventory’s pet store and `<deployment-root>/data/hd_packs/`) so `/api/v1/pet-store` and `/api/v1/hd-packs` serve the new `sha256` and `size_bytes`.
- **Automatic Client Update Detection (v3.6.2+)**:
  - Client installs write `.pack-receipt.json` (`{"sha256": ..., "size_bytes": ...}`) atomically inside `%APPDATA%\DesktopCompanion\{pets,hd-packs}\<pet_id>\`.
  - Whenever the server catalog publishes a new SHA-256 (or when a legacy pre-v3.6.2 local pack has no receipt), both **「灵伴馆」** and **「更新与反馈 → 高清高帧资源包」** automatically surface a 1-click **「更新标准版 / 更新高清 24fps 版」** button and update badge.
  - Clicking update downloads, verifies SHA-256, swaps atomically, and **hot-reloads** sprites, thumbnails, action audio, and voice pack in-place without restarting or losing settings.

---

## 4. 3-Channel App Release SOP (Single-Latest Policy)

Execute only when the user explicitly authorizes a new application version release (`X.Y.Z`):

### Step 1 · Version Bump & Test Gate
Update version string `X.Y.Z` across all versioned files:
- `pyproject.toml`
- `src/shiyi_desktop_pet/__init__.py`
- `src/shiyi_desktop_pet/product.py`
- `packaging/installer.iss` (`AppVersion=X.Y.Z`, `VersionInfoVersion=X.Y.Z.0`)
- `README.md` & `docs/新手使用指南.md` (tag, download URLs, exact MiB size after build, cloud pack sizes if changed)
- `CHANGELOG.md` (prepend release notes section)
- `tests/test_app.py`, `tests/test_documentation.py`, `tests/test_packaging.py`

Run offscreen regression suite:
```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
.\.venv\Scripts\python.exe -m pytest -q --ignore=tests/integration/test_frozen_smoke.py
```

### Step 2 · Build Frozen App, Smoke Test & Windows Installer
> **CRITICAL**: Always unset `QT_QPA_PLATFORM` before running frozen exe smoke tests or Inno Setup!
```powershell
Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean packaging\DesktopCompanion.spec
.\.venv\Scripts\python.exe -m pytest -q -s tests/integration/test_frozen_smoke.py
& "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" packaging\installer.iss
```
- *Tip*: `ISCC.exe` is 32-bit with a 128 MiB LZMA2 dictionary (`LZMADictionarySize=131072`). If it hits a transient `Out of memory` immediately after PyInstaller, run `ISCC.exe packaging\installer.iss` once standalone in a fresh process.
- Move `artifacts\桌面灵伴安装程序.exe` → `artifacts\DesktopCompanion-X.Y.Z-setup.exe`, delete the previous installer `.exe`, write lowercase `<sha256>  DesktopCompanion-X.Y.Z-setup.exe` (UTF-8 without BOM) to `artifacts\SHA256SUMS.txt`, and sync the exact MiB value into `README.md` & `docs/新手使用指南.md`.

### Step 3 · Publish Installer + File-Level Delta CAS to Hangzhou Server
Use HTTPS or an SSH tunnel bound to loopback for `COMPANION_ADMIN_URL`. Never send admin credentials over a public HTTP connection. For the tunnel, keep `ssh -N -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=yes -L 127.0.0.1:14765:127.0.0.1:<service-port> $env:COMPANION_SSH_HOST` open in a separate terminal, and set `$env:COMPANION_ADMIN_URL = "http://127.0.0.1:14765"` only after the listener starts. Read the remote port and key path from the private deployment inventory.

Load `COMPANION_ADMIN_PASSWORD` in-memory (never echo), run:
```powershell
.\.venv\Scripts\python.exe tools\publish_release.py `
  --dist-dir dist\DesktopCompanion `
  --installer-path artifacts\DesktopCompanion-X.Y.Z-setup.exe `
  --version X.Y.Z `
  --notes-file <release_notes.md> `
  --server-url "$env:COMPANION_ADMIN_URL"
```
- Uploads only changed CAS objects, publishes `files.json` & `latest.json`, verifies `/api/v1/update/latest` (`delta_available: true`), and automatically prunes the previous `.exe` and orphaned objects.

### Step 4 · Commit, Tag, Push & Replace Releases (GitHub + Gitee)
Repository follows a **single-latest policy** (keep only the latest `vX.Y.Z` tag and release across Hangzhou, GitHub, and Gitee):
```powershell
git add -A
git commit -m "feat(vX.Y.Z): <summary>"
git tag -a vX.Y.Z -m "桌面灵伴 vX.Y.Z"
git tag -d v<OLD>
git push origin main && git push origin vX.Y.Z && git push origin :refs/tags/v<OLD>
git push gitee main && git push gitee vX.Y.Z && git push gitee :refs/tags/v<OLD>
gh release create vX.Y.Z artifacts\DesktopCompanion-X.Y.Z-setup.exe artifacts\SHA256SUMS.txt --title "桌面灵伴 vX.Y.Z（...）" --notes-file <release_notes.md> --latest
gh release delete v<OLD> --yes
```
- Publish Gitee Release `vX.Y.Z` via Gitee v5 API (`POST /releases`, multipart `curl.exe -F file=@...` to `/releases/{id}/attach_files` for both installer and `SHA256SUMS.txt`, and `DELETE /releases/{old_id}` for `v<OLD>`) using `$env:GITEE_TOKEN`.

### Step 5 · Live Verification & Cleanup
1. Verify `GET "$env:COMPANION_ADMIN_URL"/api/v1/update/latest` returns `version == "X.Y.Z"`, `delta_available == true`, and exact `size_bytes` + `sha256`.
2. Send `HEAD -L` to all 3 download URLs (Hangzhou, GitHub, Gitee) and verify `HTTP 200` with identical `Content-Length`.
3. Verify `git status --short` is clean, `git ls-remote --tags` on `origin` and `gitee` shows only `vX.Y.Z`, and Hangzhou server has `0` orphan CAS objects and empty `.uploads/`.
