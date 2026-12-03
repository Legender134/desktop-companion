"""Workflow helpers: run scaffolding, seamless 9:16 padding, and isolated preview staging."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageSequence

from .align import measure_geometry
from .matting import matte_frame
from .spec import MattingConfig, PetSpec, validate_pet_id


def scaffold_pet_run(
    pet_id: str,
    display_name: str,
    run_dir: Path,
    *,
    description: str = "",
    interaction_key: str = "interact",
    interaction_label: str = "专属互动",
    force: bool = False,
) -> Path:
    """Create an isolated pet run workspace with starter pet_spec.yaml and state.json."""
    validate_pet_id(pet_id)
    root = run_dir.resolve()
    for sub in ("refs_4k", "videos", "cache", "out"):
        (root / sub).mkdir(parents=True, exist_ok=True)

    spec_path = root / "pet_spec.yaml"
    if spec_path.exists() and not force:
        raise FileExistsError(f"pet_spec.yaml already exists: {spec_path} (pass --force to overwrite)")

    desc = description or f"{display_name} 3D/2D 视频驱动高精桌宠（首尾帧锁定 + fixed_camera 零抖动 + 同步原声）。"
    yaml_text = f"""id: {json.dumps(pet_id)}
display_name: {json.dumps(display_name, ensure_ascii=False)}
description: {json.dumps(desc, ensure_ascii=False)}
reference_image: {pet_id}-master-9x16.png
output_dir: out
cache_dir: cache

atlas:
  # Compact single-form pets: 420x540 (columns_per_row: 8).
  # For rich multi-form packs, choose cell dimensions for the desired display size.
  # The packer splits atlases at action boundaries.
  cell_width: 420
  cell_height: 540
  columns_per_row: 8
  max_rows_per_atlas: 30
  webp_quality: 96
  webp_lossless: false
  highres_preview_size: [480, 640]

matting:
  model_name: isnet-anime
  alpha_floor: 16
  bg_color_tol: 28.0
  bg_semi_alpha_cap: 215
  despill_strength: 0.85
  min_component_area_ratio: 0.0015
  corner_zero_px: 4

align:
  mode: fixed_camera
  top_margin_px: 6
  bottom_margin_px: 4
  side_margin_px: 6
  height_drift_correction: true
  max_scale_adjustment: 0.08

qa:
  max_footline_drift_px: 1.5
  max_anchor_x_drift_px: 1.5
  max_area_cv: 0.25
  allow_edge_clipped_frames: 0

actions:
  idle:
    label: 静立微风
    role: idle
    video: videos/{pet_id}_idle.mp4
    frame_count: 32
    frame_ms: 95
    loop: true
    loop_close: true
    audio: false
    show_in_menu: true

  {interaction_key}:
    label: {interaction_label}
    role: interaction
    video: videos/{pet_id}_{interaction_key}.mp4
    frame_count: 40
    frame_ms: 145
    loop: false
    loop_close: true
    repeat_count: 1
    autoplay_weight: 20
    cooldown_ms: 20000
    audio: true
    audio_volume: 0.85
    audio_loop: false
    show_in_menu: true
    include_in_showcase: true

  moveRight:
    label: 轻步向右
    role: move
    direction: right
    copy_from: idle
    frame_ms: 120
    loop: true
    autoplay_weight: 10
    show_in_menu: true

  moveLeft:
    label: 轻步向左
    role: move
    direction: left
    mirror_of: moveRight
    autoplay_weight: 10
    show_in_menu: true
"""
    spec_path.write_text(yaml_text, encoding="utf-8")

    dossier_path = root / "character_dossier.md"
    if not dossier_path.exists() or force:
        dossier_text = f"""# {display_name}（`{pet_id}`）· 角色考据与桌宠动作企划书

- **作品 / 来源**：<填写作品全称>
- **企划状态**：`DRAFT`（待用户确认门禁 #1）

## 1. 线性成长时间线与阶段定版（Era & Model Lock）

| 时期 / 篇章 | 动画集数范围 | 核心外观与服装特征 | 代表法宝 / 物件 | 推荐度 |
| --- | --- | --- | --- | --- |
| <时期 A> | Ep xx–xx | <服装与气质> | <法宝/物件> | 备选 |
| **<时期 B（推荐定版）>** | **Ep xx–xx** | **<高精度建模特征>** | **<核心物件>** | **推荐** |

## 2. 视觉考据事实表（Visual Identity Sheet）

- **渲染风格**：<100% 还原原片 3D CG / 2D 画风>
- **脸型与五官**：<脸型、眉眼、准确瞳色、唇色>
- **发型与头饰**：<发色、发髻、冠饰/发饰/耳饰>
- **颈饰与上装**：<领口、肩袖、材质与配色>
- **腰带与左右不对称挂件**：
  - **画面左侧（`viewer's LEFT`）**：<待考据>
  - **画面右侧（`viewer's RIGHT`）**：<待考据>
- **下装与鞋履**：<裙摆/袍服、内衬、鞋靴>

## 3. 性格气质与体态语言（Body Language & Anti-OOC Guard）

- **性格关键词**：<待填写>
- **默认站姿与手势**：<待填写>
- **禁止出现的 OOC 行为**：<待填写>

## 4. 动作企划与道具生命周期表（Action & Prop Choreography Plan）

| 动作 Key | 菜单显示名 | Role | 帧数 × 帧时长 | 道具来源 → 动作核心 → 回收闭环 | 原声（`audio`） |
| --- | --- | --- | --- | --- | --- |
| `idle` | 静立微风 | `idle` | `32 × 95ms`（3.04s） | 无道具；呼吸、眨眼、微风拂袖发 | `false` |
| `{interaction_key}` | {interaction_label} | `interaction` | `40 × 145ms`（5.80s） | 来源：<锚点> → 掌心显化 → 表演 → 掌心原地缩化送回并 100% 熄灭后归位 | `true`（`vol=0.85`） |
| `moveRight` / `moveLeft` | 轻步向右 / 向左 | `move` | 复用 `idle` + 镜像 | 初期复用，可按需补独立走步视频 | `false` |

## 5. 4K 白昼参考镜头导航（Reference Shot List）

1. **正脸特写（中性日光）**：<剧集与时间点>
2. **完整全身站立（含鞋履）**：<剧集与时间点>
3. **关键配饰/道具特写（如有）**：<剧集与时间点>
"""
        dossier_path.write_text(dossier_text, encoding="utf-8")

    state_path = root / "state.json"
    if not state_path.exists() or force:
        state = {
            "pet_id": pet_id,
            "display_name": display_name,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "stage": "stage0_research",
            "next_action": "Complete character_dossier.md (era lock, visual sheet, action plan, 4K shot list) and get User Approval Gate #1",
            "blockers": [],
            "artifacts": {
                "dossier": str(dossier_path),
            },
        }
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    return spec_path


def pad_to_9x16_edge_clamp(
    input_path: Path,
    output_path: Path,
    *,
    target_size: tuple[int, int] = (1080, 1920),
    max_content_size: tuple[int, int] = (940, 1410),
    top_bias: float = 0.56,
    stage_temp: bool = False,
) -> dict[str, Any]:
    """Pad a standing character master to 1080x1920 using seamless edge-pixel clamping."""
    src = Image.open(input_path).convert("RGB")
    tw, th = target_size
    mw, mh = max_content_size

    scale = min(mw / src.width, mh / src.height)
    nw = max(1, round(src.width * scale))
    nh = max(1, round(src.height * scale))
    resized = src.resize((nw, nh), Image.Resampling.LANCZOS)

    arr = np.asarray(resized, dtype=np.uint8)
    pad_left = (tw - nw) // 2
    pad_right = tw - nw - pad_left
    pad_total_y = th - nh
    pad_top = round(pad_total_y * top_bias)
    pad_bottom = pad_total_y - pad_top

    padded = np.pad(
        arr,
        ((pad_top, pad_bottom), (pad_left, pad_right), (0, 0)),
        mode="edge",
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(padded, mode="RGB").save(output_path)

    staged_path: str | None = None
    if stage_temp:
        tmp_dst = Path(tempfile.gettempdir()) / output_path.name
        shutil.copy2(output_path, tmp_dst)
        staged_path = str(tmp_dst)

    return {
        "input": str(input_path.resolve()),
        "output": str(output_path.resolve()),
        "content_box": [pad_left, pad_top, nw, nh],
        "canvas_size": [tw, th],
        "staged_temp": staged_path,
    }


def _measure_core_body(frame: Image.Image) -> tuple[float, float, float]:
    """Measure (anchor_x, footline_y, central_body_height) resistant to raised weapons/swords."""
    geom = measure_geometry(frame)
    alpha = np.asarray(frame.getchannel("A"))
    h, w = alpha.shape
    half_band = max(12, int((geom.bbox[2] - geom.bbox[0]) * 0.14))
    cx = int(round(geom.anchor_x))
    x0 = max(0, cx - half_band)
    x1 = min(w, cx + half_band + 1)
    ys, _ = np.nonzero(alpha[:, x0:x1] >= 24)
    head_y = float(ys.min()) if ys.size else float(geom.bbox[1])
    body_h = max(10.0, geom.footline_y - head_y)
    return geom.anchor_x, geom.footline_y, body_h


def align_keyframe_to_base(
    base_9x16_path: Path,
    target_path: Path,
    output_path: Path,
    *,
    scale_override: float | None = None,
    stage_temp: bool = False,
) -> dict[str, Any]:
    """Scale and align Pose B (armed/alt-form keyframe) onto Pose A's exact footline & X-anchor on a 1080x1920 canvas."""
    base_rgb = Image.open(base_9x16_path).convert("RGB")
    target_rgb = Image.open(target_path).convert("RGB")
    tw, th = base_rgb.size

    mat_cfg = MattingConfig()
    base_matted = matte_frame(base_rgb, mat_cfg)
    target_matted = matte_frame(target_rgb, mat_cfg)

    base_ax, base_fy, base_h = _measure_core_body(base_matted)
    tgt_ax, tgt_fy, tgt_h = _measure_core_body(target_matted)

    scale = float(scale_override) if scale_override is not None else (base_h / tgt_h)
    nw = max(1, round(target_rgb.width * scale))
    nh = max(1, round(target_rgb.height * scale))
    resized = target_rgb.resize((nw, nh), Image.Resampling.LANCZOS)
    arr = np.asarray(resized, dtype=np.uint8)

    # Destination top-left so (tgt_ax * scale, tgt_fy * scale) lands exactly on (base_ax, base_fy)
    dx = round(base_ax - tgt_ax * scale)
    dy = round(base_fy - tgt_fy * scale)

    # Build canvas with seamless edge-pixel clamping in both axes
    ys = np.clip(np.arange(th) - dy, 0, nh - 1)
    xs = np.clip(np.arange(tw) - dx, 0, nw - 1)
    aligned = arr[np.ix_(ys, xs)]

    output_path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(aligned, mode="RGB").save(output_path)

    staged_path: str | None = None
    if stage_temp:
        tmp_dst = Path(tempfile.gettempdir()) / output_path.name
        shutil.copy2(output_path, tmp_dst)
        staged_path = str(tmp_dst)

    return {
        "base": str(base_9x16_path.resolve()),
        "target": str(target_path.resolve()),
        "output": str(output_path.resolve()),
        "canvas_size": [tw, th],
        "applied_scale": round(scale, 5),
        "base_anchor": [round(base_ax, 2), round(base_fy, 2), round(base_h, 2)],
        "target_anchor_before": [round(tgt_ax, 2), round(tgt_fy, 2), round(tgt_h, 2)],
        "paste_offset": [dx, dy],
        "staged_temp": staged_path,
    }


def stage_isolated_preview(
    spec: PetSpec,
    *,
    repo_root: Path,
) -> dict[str, Any]:
    """Copy built pet pack into clean preview_pets/, verify DesktopCompanion runtime, and generate .bat launcher."""
    src_pack = spec.output_dir / spec.pet_id
    if not (src_pack / "pet.json").is_file():
        raise FileNotFoundError(f"Built pet pack not found: {src_pack} (run `build` first)")

    preview_pets_root = spec.base_dir / "preview_pets"
    dst_pack = preview_pets_root / spec.pet_id
    if dst_pack.exists():
        shutil.rmtree(dst_pack)
    shutil.copytree(src_pack, dst_pack)

    # Runtime admission + Fusion UI PetPreviewStore check against the exact staged pack
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtGui import QGuiApplication
    from shiyi_desktop_pet.animation_catalog import AnimationCatalog
    from shiyi_desktop_pet.pet_registry import PetRegistry

    _app = QGuiApplication.instance() or QGuiApplication([])
    reg = PetRegistry(
        bundled_root=preview_pets_root.resolve(),
        user_root=None,
        validator=AnimationCatalog.load_definition,
    )
    snap, validated = reg.refresh_with_selected((spec.pet_id,))
    pet_def = snap.by_id(spec.pet_id)
    if pet_def is None or not isinstance(validated, AnimationCatalog):
        raise RuntimeError(f"PetRegistry rejected staged pack {dst_pack}: {snap.issues}")
    catalog = validated
    preview = snap.previews.get(spec.pet_id)
    if preview is None or preview.avatar.isNull() or preview.figure.isNull():
        raise RuntimeError(f"PetPreviewStore failed to capture UI previews for {spec.pet_id}")

    action_summary: dict[str, dict[str, Any]] = {}
    for action_id in catalog.action_ids:
        ad = catalog.definition(action_id)
        frames = catalog.rendered_frames(action_id)
        action_summary[str(action_id)] = {
            "frames": len(frames),
            "size": [frames[0].image.width(), frames[0].image.height()],
            "audio": ad.audio_path.name if ad.audio_path else None,
            "audio_volume": ad.audio_volume if ad.audio_path else None,
        }

    # Export 1:1 keyframe hero strip for Primary Brain inspection
    qa_dir = spec.output_dir / "qa"
    hero_path = qa_dir / "hero_strip_1to1.png"
    hero_panels: list[tuple[str, Image.Image]] = []
    for act in spec.actions:
        if act.video is None:
            continue
        webp_p = qa_dir / f"{act.name}_cell_{spec.atlas.cell_width}x{spec.atlas.cell_height}.webp"
        if not webp_p.is_file():
            continue
        seq = [f.convert("RGBA") for f in ImageSequence.Iterator(Image.open(webp_p))]
        if not seq:
            continue
        picks = [0, len(seq) // 2] if act.role == "idle" else [
            max(0, int(len(seq) * 0.2)),
            len(seq) // 2,
            min(len(seq) - 1, int(len(seq) * 0.82)),
        ]
        for idx in picks:
            hero_panels.append((f"{act.name} f{idx:02d}", seq[idx]))

    if hero_panels:
        cw, ch = hero_panels[0][1].size
        strip = Image.new("RGBA", (cw * len(hero_panels), ch), (22, 26, 34, 255))
        draw = ImageDraw.Draw(strip)
        for i, (label, fr) in enumerate(hero_panels):
            strip.alpha_composite(fr, (i * cw, 0))
            draw.text((i * cw + 12, 10), label, fill=(235, 242, 255, 255))
        strip.convert("RGB").save(hero_path)

    # Generate isolated double-click .bat launcher
    pythonw = (repo_root / ".venv" / "Scripts" / "pythonw.exe").resolve()
    launcher_path = spec.base_dir / f"启动{spec.display_name}预览.bat"
    bat = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        f'cd /d "{repo_root.resolve()}"\r\n'
        'set "APPDATA=%~dp0preview_appdata"\r\n'
        f'start "" "{pythonw}" -m shiyi_desktop_pet --pets-dir "%~dp0preview_pets" --pet {spec.pet_id}\r\n'
    )
    launcher_path.write_bytes(bat.encode("utf-8"))

    return {
        "pet_id": spec.pet_id,
        "format_version": catalog.sprite_version,
        "forms": [form.key for form in catalog.forms],
        "sequences": [seq.key for seq in catalog.sequences],
        "has_audio": catalog.has_audio,
        "ui_preview": {
            "avatar_size": [preview.avatar.width(), preview.avatar.height()],
            "figure_size": [preview.figure.width(), preview.figure.height()],
            "dominant_color": preview.color,
        },
        "preview_pack": str(dst_pack),
        "launcher": str(launcher_path),
        "hero_strip": str(hero_path) if hero_panels else None,
        "actions": action_summary,
    }
