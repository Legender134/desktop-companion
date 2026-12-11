# Google Flow Automated Upload & 4K Download Runbook

Battle-tested browser automation procedure using `chrome-devtools` MCP.

## 1. Upload Standing Master via Sanctioned `%TEMP%` Path

`chrome-devtools` MCP (`upload_file`) restricts file reads to `os.tmpdir()` (`%TEMP%`, i.e., `C:\Users\<user>\AppData\Local\Temp\`) when no `--workspace` flag is configured.

1. Run `pad-9x16 --stage-temp` first:
   ```powershell
   .\.venv\Scripts\python.exe -m tools.pet_pipeline pad-9x16 `
     --input work/pet-runs/<pet_id>/<pet_id>-master.png `
     --output work/pet-runs/<pet_id>/<pet_id>-master-9x16.png `
     --stage-temp
   ```
   This writes `%TEMP%\<pet_id>-master-9x16.png`.
2. In Chrome (`chrome-devtools` MCP), open `https://flow.google.com/` (or an existing project URL).
3. Click the upload/add-media trigger (`添加素材` / `+` / file input) and call `upload_file` with `filePath: "C:\\Users\\<user>\\AppData\\Local\\Temp\\<pet_id>-master-9x16.png"`.
   - **Do NOT** use the built-in `browser` subagent for Flow uploads — its `setInputFiles` is blocked on protected authentication pages (`flow.google.com`).

## 2. Configure First-and-Last Frame Lock (9:16, Max-Quality Policy)

> **User Policy — Credits Are Abundant, Always Prioritize Maximum Quality**: Never skimp on Google Flow credits. Always pick the highest-quality video generation tier available for frame-locked mode, generate multiple takes on tricky choreography to cherry-pick the best one, re-roll immediately on any visual defect, and **ALWAYS** download `4K 已高清重塑` for every final clip.

1. Switch prompt mode to **Frames to Video** (`首尾帧` / `帧到视频`), aspect ratio **9:16 (Portrait)** for standard pet actions AND for the **FG character track** of wide-canvas spells, or **16:9 (Landscape)** ONLY for the **pure-black (`#000000`, zero-character) BG VFX track** of 1-on-1 user-aligned wide-canvas `addon-packs` actions (see [wide-canvas-dual-track-pipeline.md](./wide-canvas-dual-track-pipeline.md)). Select the highest-quality model/quality setting available.
2. Set outputs to **2–4** per run for complex/hero actions (flight, 遁光, multi-prop interactions, form transitions, wide-spell segments) so Primary Brain can visually cherry-pick the sharpest, cleanest take (1–2 outputs is fine for simple `idle` breathing loops).
3. Assign the uploaded `<pet_id>-master-9x16.png` (or `Pose A → Pose B`, `Pose F → Pose F`, `Pose A → FG1 → FG2 → Pose A`, or `BG0_black → BG1 → BG2 → BG0_black`) to **BOTH** Start Frame (`首帧`) and End Frame (`尾帧`).
4. Paste the prompt from `prompt-templates.md` and click Generate (`开始生成`).
5. Use `schedule` (one-shot timer, ~75–95s) rather than polling loops to wait for video generation. **BEFORE spending 50 credits on `4K 已高清重塑`**, inspect the base take's **1:1 face crops** + hand/prop stability + motion cleanliness — and for multi-segment wide spells, **trim seam static frames and get user sign-off on the rough-composite MP4 first**, recording final winning `project_id` + clip `uuid`s in `upscale_4k_plan.json` before triggering sequential 4K upscales!

## 3. Mandatory `4K 已高清重塑` Sequential Download (No 1080p Compromise)

- **ALWAYS download `4K 已高清重塑 · 消耗 50 个点数`** (true `2160×3840`, high bitrate, 48kHz stereo synchronized audio) for every winning final clip. Never downgrade production clips to 1080p/720p to save credits — the 4× pixel density produces dramatically cleaner `BiRefNet_HR-matting` 2K alpha matting on fine hair strands, sheer sleeves, and glowing FX, and keeps `296×382` / `420×540` desktop cells and 2× HiDPI HD packs razor-sharp.
- **NEVER trigger multiple HD/4K upscales concurrently** — Flow displays `"不要同时启动多个高清重塑作业"` and drops/fails concurrent jobs. Trigger one, wait ~60–90s via `schedule`, verify the `*_4k.mp4` file landed in `C:\Users\<user>\Downloads\`, then trigger the next.

## 4. Verify & Stage Downloaded Videos

```powershell
Copy-Item "$env:USERPROFILE\Downloads\<video_1>_4k.mp4" "work\pet-runs\<pet_id>\videos\<pet_id>_idle.mp4" -Force
ffprobe -v error -show_entries stream=codec_type,width,height,r_frame_rate,sample_rate,channels,duration -of default=noprint_wrappers=1 "work\pet-runs\<pet_id>\videos\<pet_id>_idle.mp4"
```

Confirm:
- Video stream: `2160×3840` (9:16 portrait) or `3840×2160` (16:9 wide addon-pack), mandatory 4K production upscale, `24/1` fps, `~7.92s`
- Audio stream (if `audio: true` is desired): `aac`, `48000 Hz`, `2` channels
