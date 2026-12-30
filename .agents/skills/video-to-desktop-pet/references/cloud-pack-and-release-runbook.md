# Full-Cloud Colab 60fps UHD, 3-Tier Cloud Packs & Ed25519 CAS Release Runbook (v3.8.0+)

This runbook complements [SKILL.md](../SKILL.md) for:
1. Studio-grade **`BiRefNet_HR-matting` (2048×1152 FP16)** & **Full-Cloud Google Colab GPU+CPU 3-Tier Building (`tools/colab_vfi60_build.py`)**,
2. **Mandatory Blind Subagent Multi-Batch Ear-QA Voice Packs (`voice.json`)**,
3. **3-Tier Cloud Packs (`轻享 standard` / `原画 hd 24fps` / `母带 uhd 60fps`) & Direct SSH Publishing with `hd_packs` Hardlink Dedup**, and
4. **3-Channel App Release** (Hangzhou Ed25519 Offline-Signed Immutable CAS + GitHub + Gitee, single-latest policy) & Post-Release Cleanup.

> **Security & General LLM Policy**:
> - Never hardcode or echo SSH private keys, Ed25519 private seeds, `COMPANION_ADMIN_PASSWORD`, or `GITEE_TOKEN` in scripts, logs, or committed files. Load secrets in-memory and clear in `finally`.
> - Never pin general reasoning/coding/chat LLMs here; let the runtime follow current quota. Only specialized media/vision models (`GPT-Image 2.6`, Google Flow `Omni 1.2 Flash`, `RealESRGAN_x2plus`, `GIMM-VFI-R-P`, `BiRefNet_HR-matting`) are explicitly pinned.

---

## 1. Full-Cloud Google Colab GPU+CPU Build (`tools/colab_vfi60_build.py`) vs Local GPU

### Why Colab-First (Never Hog the User's Local PC)
Heavy matting, AI super-resolution, 60fps optical-flow frame interpolation, and multi-gigabyte WebP `rowStrips` encoding + ZIP packaging can peg a desktop PC for hours. Run **both GPU phases and CPU packaging phases** end-to-end on **Google Colab (L4 / A100 / G4)** backed by Google Drive (`DesktopCompanion_UHD/`), leaving the user's PC completely free.

### 4 Serialized Phases in `tools/colab_vfi60_build.py`
1. **Phase 0.5 (`RealESRGAN_x2plus`, FP16 standalone RRDBNet, zero `basicsr` dependency)**: Runs only on source clips below `sr_min_height` (e.g., 720p/1080p clips → 2× AI-SR → Lanczos to 2048p/2160p).
2. **Phase 1 (`GIMM-VFI-R-P`, FP16, `ds_factor=0.5`)**: Continuous 24 FPS → 60 FPS frame interpolation on 2048p/2160p studio plates.
3. **Phase 2 (`BiRefNet_HR-matting`, FP16, 2048×1152)**: In-process GPU alpha matting + multi-thread CPU optical FX rescue (`rescue_optical_fx`, `rescue_detached_fx`, `luminous_glow_clean`, `glow_subject_mask`, `recover_luminous_trails`, `opaque_glow_regions`, `glow_only_regions`).
4. **Phase 3 (CPU Packaging & QA)**: `FrameAligner` + `pack_and_verify` for requested tiers (`standard` / `hd` / `uhd`), emitting `rowStrips` sharded WebP atlases, synced 48 kHz action audio, dual-backdrop QA sheets, 60fps VFI motion strips, 1:1 native-pixel detail crops, and SHA-256 verified ZIP archives.

### Mandatory Colab Discipline
- **Idempotent Resume / Zero Redundant Recompute**: Before invoking any Colab stage, check deterministic completed artifacts on Google Drive / Colab cache (`sha256` + phase marker). **Never re-run upscale, VFI, matting, or packing on already-verified clips/tiers.**
- **Mandatory Post-Build Teardown**: Immediately after verifying final ZIP SHA-256 hashes on Google Drive and downloading them locally, **disconnect and delete the Colab runtime** so compute units are never leaked.

### Local Fallback GPU Matting Architecture (Small Fixes / Quick Previews Only)
- `tools/pet_pipeline/matting.py` delegates to `tools/pet_pipeline/_birefnet_gpu_worker.py` in isolated venv `%USERPROFILE%\.venvs\pet-matting-gpu\Scripts\python.exe` (override via `PET_MATTING_GPU_PYTHON`), weights cached at `%USERPROFILE%\.cache\pet-matting-sota\birefnet_hr_matting`.

### Mandatory White + Dark Dual-Desktop + 1:1 Face Crop QA Gate
Inspect every rebuilt action's QA renders via `read_file`:
- **1:1 Face & Ornament Crop**: Verify exact face likeness and razor-sharp detail against `refs_4k/ref_front_face.png` and approved master. Hard-fail any blur or drift.
- **White desktop (`#FFFFFF`)**: Catches white-dress / pale-silk translucency bleed and dark gray halo/smudge around outer glow.
- **Dark desktop (`#11151F`)**: Catches trapped studio-gray pockets between hair strands, sleeves, ribbons, capes, and inner rings.
- **60fps VFI Strip** (for `uhd`): Catches ghost limbs, doubled props, or flicker across interpolated mid-frames.

---

## 2. Voice Pack Integration (`voice.json` + WAV) & Blind Subagent Ear-QA — Mandatory

Character voice packs are **mandatory** for every official pet across all 3 tiers (`standard`, `hd`, `uhd`). DesktopCompanion plays voice WAVs through an independent reusable `QSoundEffect` channel (avoiding Qt 6.11 Windows `QMediaPlayer` early cutoff on mono 48 kHz WAVs) with click-to-speak (`voice_on_click_enabled`), RMS lip-sync envelope (`voice_envelope.py`), and non-conflict mutex against active actions and music.

1. During **Stage 0**, sweep **all** official canon episodes featuring the character (regardless of view count) to inventory canon lines, timestamps, vocal tone, and verbatim subtitles in `character_dossier.md`.
2. Extract clean PCM WAV clips (`≤ 8 MiB` each) with vocal isolation / BGM cleanup into `work/voice-collection/library/<character>/clean/`.
3. **Blind Multi-Batch Ear-QA (Anti-Context-Bloat Rule)**:
   - **Never** batch-`read_file` 40–80 audio files inside Primary Brain's main conversation context.
   - Dispatch blind `research` subagents in batches of **15–20 clips** to audition each WAV (or lightweight temp MP3) against its verbatim subtitle and character tone — rejecting any clip with BGM bleed, noise bursts, clipped syllables, tail cutoff, or wrong speaker.
   - Record approved clips (`passed_round1` / `passed_round2`) in `work/voice-collection/library/voice_catalog.json`.
4. Import into source pet pack directories (`src/shiyi_desktop_pet/resources/pets/<pet_id>/`):
   ```powershell
   .\.venv\Scripts\python.exe tools\import_voice_library.py src\shiyi_desktop_pet\resources\pets\<pet_id>
   ```
   *(Cross-variant reuse: `import_voice_library.py` filters by `clip.pet_id == definition.pet_id`; when building a separate 3D/HD variant such as `nangongwan3d`, reuse the Ear-QA-passed WAVs from `work/voice-collection/library/<character>/clean/`, remap `actions` in `voice.json`, and validate with `load_voice_pack()`.)*
5. All 3 tiers (`standard`, `hd`, `uhd`) automatically bundle the identical verified `voice.json` + `voice_*.wav` files.
6. **Music Pack Audio Format Rule**: App/cloud music (`rmji-ost`, `music.json`) MUST use **48 kHz stereo AAC-LC `.m4a` (`-b:a 128k -movflags +faststart`)** — NEVER `.ogg` (frozen Windows builds use WMF `windowsmediaplugin.dll` without FFmpeg DLLs).

---

## 3. 3-Tier Cloud Packing & Direct SSH Publishing

Since v3.5.0, the Windows installer bundles **only `shiyi`** (`~24.7 MiB`). All other official pets (`nangongwan`, `songyu`, `ziling`, `nangongwan3d`, and future characters) live in `src/shiyi_desktop_pet/resources/pets/<pet_id>/` (excluded from wheel/PyInstaller via `pyproject.toml`) for regression tests and cloud pack distribution.

### A. Tier Profiles (`tools/build_hd_packs.py` `TIER_PROFILES`)
- **`standard` (轻享)**: `pixel_ratio: 1.0`, ~11–12 FPS (`target_frame_ms: 90`), `296×382` or `384×496`, `row_strips: false`. Fast derivation from a verified 24fps HD archive without re-running matting:
  ```powershell
  $env:QT_QPA_PLATFORM = 'offscreen'
  .\.venv\Scripts\python.exe tools\build_standard_from_hd.py
  ```
- **`hd` (原画 24fps)**: `pixel_ratio: 1.5–2.0`, 24 FPS (`target_frame_ms: 42`), `576×744` or `592×764`, `row_strips: true`, `webp_quality: 86–88` (`artifacts/hd-packs/<pet_id>-hd-vX.Y.Z.zip`).
- **`uhd` (母带 60fps)**: `pixel_ratio: 3.0–4.0`, 60 FPS (`target_frame_ms: 17`), `1152×1488` or `1184×1528`, `row_strips: true`, `webp_quality: 84` (`artifacts/uhd-packs/<pet_id>-uhd-vX.Y.Z.zip`, `~797 MiB – 1.1 GiB`), built on Colab via `tools/colab_vfi60_build.py`.
- Validate every tier ZIP via `_safe_extract_pet_zip` + `PetRegistry` + `AnimationCatalog.validate_atlases()` (`QT_QPA_PLATFORM=offscreen`).

### B. SSH deployment with a verified key
> **CRITICAL — Never Use GitHub or Gitee as Pack Staging**:
> - GitHub `release-assets.githubusercontent.com` stalls at `0 B/s` from Hangzhou.
> - Gitee enforces a `1 GiB` per-repo release attachment quota.
> - For an approved deployment, resolve `$env:COMPANION_SSH_HOST` using the local SSH configuration. Verify the pinned host key and the service identity first. Keep login names, addresses, identity files, service paths and ownership in the private deployment inventory.

Publishing workflow:
1. `scp` verified ZIPs + transparent WebP previews directly to `/tmp/` on `$env:COMPANION_SSH_HOST`, verify SHA-256 on server, move atomically into the private deployment inventory’s pet store, update `data/pet_store/manifest.json` atomically, and set the service account ownership from that inventory.
2. **Zero-Copy Hardlink for Legacy `/api/v1/hd-packs` Compatibility**:
   For each 24fps HD pack `<pet>-hd-vX.Y.Z.zip`, hardlink instead of duplicating bytes on `/dev/vda3`:
   ```bash
   ln -f /opt/desktop-companion-server/data/pet_store/<fn> /opt/desktop-companion-server/data/hd_packs/<fn>
   ```
   Update `data/hd_packs/manifest.json` with matching `sha256` & `size_bytes` (saves `~586+ MiB` with zero compatibility loss).
3. **Wide-Canvas Addon-Packs Holdback Rule**: Never touch or publish `<deployment-root>/data/addon_packs/` until the user explicitly inspects and approves every wide-canvas action 1-on-1.
4. **Automatic Client Update Detection (`v3.6.2+` / `v3.8.0+`)**:
   - Client installs write `.pack-receipt.json` (`{"sha256": ..., "size_bytes": ...}`) inside `%APPDATA%\DesktopCompanion\{pets,hd-packs,uhd-packs}\<pet_id>\`.
   - Whenever `/api/v1/pet-store` serves a new SHA-256, 「灵伴馆」 surfaces 1-click hot-reload without restarting or requiring an app update.

---

## 4. 3-Channel App Release SOP (v3.8.0 Ed25519 Signed Immutable CAS, Single-Latest Policy)

Execute only when the user explicitly authorizes a new application version release (`X.Y.Z`):

### Step 1 · Version Bump & Test Gate
Update version string `X.Y.Z` across all versioned files (`pyproject.toml`, `src/shiyi_desktop_pet/__init__.py`, `src/shiyi_desktop_pet/product.py`, `packaging/installer.iss`, `README.md`, `docs/新手使用指南.md`, `CHANGELOG.md`, and version test assertions), then run:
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
- *Tip*: `ISCC.exe` is 32-bit with a 128 MiB LZMA2 dictionary. If it hits transient `Out of memory` right after PyInstaller, run `ISCC.exe packaging\installer.iss` once standalone.
- Move `artifacts\桌面灵伴安装程序.exe` → `artifacts\DesktopCompanion-X.Y.Z-setup.exe`, delete the previous installer `.exe`, write lowercase `<sha256>  DesktopCompanion-X.Y.Z-setup.exe` (UTF-8 without BOM) to `artifacts\SHA256SUMS.txt`, and sync the exact MiB value into `README.md` & `docs/新手使用指南.md`.

### Step 3 · Publish Offline Ed25519-Signed Release + Immutable CAS Objects to Hangzhou
Use HTTPS or an SSH tunnel bound to loopback for `COMPANION_ADMIN_URL`. Never send admin credentials over a public HTTP connection. For the tunnel, keep `ssh -N -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=yes -L 127.0.0.1:14765:127.0.0.1:<service-port> $env:COMPANION_SSH_HOST` open in a separate terminal, and set `$env:COMPANION_ADMIN_URL = "http://127.0.0.1:14765"` only after the listener starts. Read the remote port and key path from the private deployment inventory. The installer and pet pack tools use `COMPANION_ADMIN_URL` unless an explicit admin origin is passed. Never put the password in command history.

Load `COMPANION_ADMIN_PASSWORD` in-memory (never echo), and pass the offline Ed25519 signing key (`"$env:COMPANION_RELEASE_SIGNING_KEY"`, never commit or echo!):
```powershell
.\.venv\Scripts\python.exe tools\publish_release.py `
  --dist-dir dist\DesktopCompanion `
  --installer-path artifacts\DesktopCompanion-X.Y.Z-setup.exe `
  --version X.Y.Z `
  --notes-file <release_notes.md> `
  --server-url "$env:COMPANION_ADMIN_URL" `
  --signing-key "$env:COMPANION_RELEASE_SIGNING_KEY" `
  --key-id release-2026-01
```
- Uploads only missing CAS objects (`/admin/api/release/object/<sha256>`), publishes immutable `file-manifests/<digest>.json` + Ed25519-signed `latest.json`, and verifies `delta_available == false`, `cas_objects_available == true`, and `cas_objects_url_template == "/api/v1/update/objects/{sha256}"`.
- Single-latest server prune: remove `_previous` old installer `.exe`, superseded `file-manifests/*.json`, and unreferenced orphan CAS objects via `ssh $env:COMPANION_SSH_HOST`, then restart `desktop-companion-server`.

### Step 4 · Commit, Tag, Push & Replace Releases (GitHub + Gitee)
Repository follows a **single-latest policy** (keep only `vX.Y.Z` across Hangzhou, GitHub, and Gitee):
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
- Publish Gitee Release `vX.Y.Z` via Gitee v5 API (`POST /releases`, multipart `curl.exe -F file=@...` for installer + `SHA256SUMS.txt`, and `DELETE /releases/{old_id}` for `v<OLD>`) using `$env:GITEE_TOKEN`.

### Step 5 · Live Verification & Post-Release Cleanup
1. Verify all 6 live endpoints externally:
   - Live Ed25519 signature of `/api/v1/update/latest` matches embedded public key (`key_id=release-2026-01`), `version == "X.Y.Z"`, `files_manifest_sha256` matches `/api/v1/update/files`.
   - `GET /api/v1/update/delta` returns **`HTTP 410 Gone`** (retired).
   - `GET /api/v1/update/objects/<sha256>` returns **`HTTP 200`** with `Cache-Control: public, max-age=31536000, immutable`.
   - Every published archive in `/api/v1/pet-store` and hardlinked `/api/v1/hd-packs` returns `HTTP 200` with exact `Content-Length` & SHA-256 (matching local `.pack-receipt.json` if installed).
   - `/api/v1/addon-packs` and `/api/v1/music-packs` match expected published state.
   - `HEAD -L` to Hangzhou, GitHub, and Gitee installer URLs all return `HTTP 200` with identical `Content-Length`.
2. Clean regenerable local build clutter (`work/uhd-work/`, `work/modular-staging/`, `work/review-gallery/`, `work/pet-runs/*/cache`, old `artifacts/` staging dirs, duplicate `Downloads` Flow `.mp4`s, `%TEMP%\colab_upload\` DesktopCompanion bundles) and server `/tmp` + old backups — **never** deleting raw source `videos/`, `refs_4k*`, `voice_sidecar/`, `audio_custom/`, offline signing material, or the private SSH identity.
3. Confirm `DesktopCompanion.exe --self-test` exits `0`, `git status --short` is clean, and `git ls-remote --tags` on `origin` and `gitee` shows only `vX.Y.Z`.
