"""Generate a standalone, zero-install, file:///-compatible HTML Video & 24fps Animation Review Gallery.

Usage:
    python tools/build_review_gallery.py --out work/review-gallery
"""

from __future__ import annotations

import argparse
import html
import json
import os
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

NEW_OR_REBUILT: dict[str, set[str]] = {
    "nangongwan3d": {
        "reincarnationMoon", "reincarnationShockwave", "reincarnationLight", "lotusMoonDharma", "moonVeilSeal",
        "shatteredMoonDomain",
        "ringInferno", "luoyunMoonPetalArray",
        "takeoffRight", "moveRight", "landRight",
        "ringTakeoffRight", "ringMoveRight", "ringLandRight", "ringBurstRight",
        "luoyunTakeoffRight", "luoyunMoveRight", "luoyunLandRight", "luoyunBurstRight",
        "ringFlameWard", "ringTwinOrbit", "ringFeatherRain", "ringCondense", "ringPhoenixLock",
        "blueFlowerGaze", "eavesRainCatch", "jadeSlipMessage", "adjustHairRibbon", "herbTending",
        "speak", "ringSpeak", "luoyunSpeak", "burstRight",
    },
    "songyu": {
        "takeoffRight", "moveRight", "landRight",
        "bellTakeoffRight", "bellMoveRight", "bellLandRight", "bellBurstRight",
        "shadeGaze", "offerGift", "sectSalute",
        "bellSoundDome", "bellSenseScan", "bellMultiChime", "bellCharmInspect",
        "guzhengSlowLyric", "guzhengPassionateStrum", "guzhengTunePause",
    },
    "ziling": {
        "whiteMistRiftGaze", "whiteOceanWard", "whiteSleeveTouchPin",
        "shortSwordStance", "lanternKeepsake",
        "tiannanPourTeapot", "tiannanDoorwaySalute", "tiannanPetalCatch",
    },
    "mazhimo": {
        "idle", "speak", "strokeBeard", "feichangdeHao", "scholarSalute",
        "sketchAlbum", "drinkGourd", "serveTea", "jadeSlipMessage",
        "haoranBaguaSeal", "twoFingerInkSeal", "substituteEscape",
        "takeoffRight", "moveRight", "landRight", "burstRight",
        "summonBrush", "dismissBrush", "brushIdle", "brushSpeak",
        "inkVortexScroll", "inkBirdsPainting", "inkTaijiVortex", "inkDragonGuiyuan",
        "brushTakeoffRight", "brushMoveRight", "brushLandRight", "brushBurstRight",
        "rideBrushTakeoffRight", "rideBrushMoveRight", "rideBrushLandRight",
    },
}

VIDEO_MAP_SOURCES: dict[str, tuple[Path, Path]] = {
    "nangongwan3d": (
        REPO_ROOT / "work/pet-runs/nangongwan3d/pet_spec.yaml",
        REPO_ROOT / "work/pet-runs/nangongwan3d",
    ),
    "songyu": (
        REPO_ROOT / "work/pet-runs/songyu-video-poc/pet_spec.yaml",
        REPO_ROOT / "work/pet-runs/songyu-video-poc",
    ),
    "ziling": (
        REPO_ROOT / "work/pet-runs/ziling/pet_spec_v5_1.yaml",
        REPO_ROOT / "work/pet-runs/ziling",
    ),
    "mazhimo": (
        REPO_ROOT / "work/pet-runs/mazhimo/pet_spec.yaml",
        REPO_ROOT / "work/pet-runs/mazhimo",
    ),
}


def _rel_url(from_dir: Path, target: Path) -> str:
    rel = os.path.relpath(target.resolve(), from_dir.resolve())
    return Path(rel).as_posix()


def _load_spec_videos(pet_id: str) -> dict[str, Path]:
    import yaml

    spec_path, base_dir = VIDEO_MAP_SOURCES[pet_id]
    raw = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    out: dict[str, Path] = {}
    actions = raw.get("actions") or {}
    for key, cfg in actions.items():
        if not isinstance(cfg, dict):
            continue
        vid = cfg.get("video")
        if vid:
            vp = (base_dir / vid).resolve()
            if vp.is_file():
                out[key] = vp
    # Propagate mirror_of / copy_from video references if direct video omitted
    for key, cfg in actions.items():
        if key in out or not isinstance(cfg, dict):
            continue
        ref = cfg.get("mirror_of") or cfg.get("copy_from")
        if ref and ref in out:
            out[key] = out[ref]
    return out


def _load_builtin_music(gallery_dir: Path) -> list[dict[str, Any]]:
    music_dir = REPO_ROOT / "src/shiyi_desktop_pet/resources/music"
    catalog_path = music_dir / "music_catalog.json"
    if not catalog_path.is_file():
        return []
    raw = json.loads(catalog_path.read_text(encoding="utf-8"))
    out: list[dict[str, Any]] = []
    for tr in raw.get("tracks") or []:
        tp = music_dir / tr["file"]
        if tp.is_file():
            out.append({
                "id": tr["id"],
                "title": tr["title"],
                "artist": tr.get("artist", ""),
                "category": tr.get("category", "ost"),
                "durationMs": tr.get("durationMs", 0),
                "url": _rel_url(gallery_dir, tp),
            })
    return out


def _collect_pet(pet_id: str, pack_dir: Path, gallery_dir: Path) -> dict[str, Any]:
    pet_json = json.loads((pack_dir / "pet.json").read_text(encoding="utf-8"))
    spec_videos = _load_spec_videos(pet_id)

    # Build form membership map
    forms_meta = []
    action_to_form: dict[str, str] = {}
    for fkey, fcfg in (pet_json.get("forms") or {}).items():
        flabel = fcfg.get("label") or fkey
        forms_meta.append({"key": fkey, "label": flabel})
        for field in (
            "idleAction", "speakingAction", "moveRightAction", "moveLeftAction",
            "burstRightAction", "burstLeftAction", "representativeAction",
        ):
            ak = fcfg.get(field)
            if ak and ak not in action_to_form:
                action_to_form[ak] = fkey
        for ak in (fcfg.get("interactionActions") or []):
            if ak not in action_to_form:
                action_to_form[ak] = fkey
        for list_field in ("extraMoveRightActions", "extraMoveLeftActions"):
            for ak in (fcfg.get(list_field) or []):
                if ak not in action_to_form:
                    action_to_form[ak] = fkey

    # Assign takeoff/land/transform actions to sensible forms
    actions_raw = pet_json.get("actions") or {}
    for ak, acfg in actions_raw.items():
        if ak in action_to_form:
            continue
        for fld in ("takeoffAction", "landAction"):
            pass
        if ak.startswith("ring") or ak in ("summonRing", "dismissRing"):
            action_to_form[ak] = "vermilion" if "vermilion" in (pet_json.get("forms") or {}) else "default"
        elif ak.startswith("luoyun") or ak in ("enterLuoyun", "exitLuoyun"):
            action_to_form[ak] = "luoyun" if "luoyun" in (pet_json.get("forms") or {}) else "default"
        elif ak.startswith("bell") or ak in ("summonBell", "dismissBell"):
            action_to_form[ak] = "bell" if "bell" in (pet_json.get("forms") or {}) else "default"
        elif ak.startswith("guzheng") or ak in ("summonGuzheng", "dismissGuzheng"):
            action_to_form[ak] = "guzheng" if "guzheng" in (pet_json.get("forms") or {}) else "default"
        elif ak.startswith("white") or ak in ("enterWhite", "exitWhite"):
            action_to_form[ak] = "whiteForm"
        elif ak.startswith("farewell") or ak in ("revealVeil", "exitFarewell"):
            action_to_form[ak] = "lanternFarewell"
        elif ak.startswith("tiannan") or ak in ("enterTiannan", "exitTiannan"):
            action_to_form[ak] = "tiannan"
        elif ak.startswith("glamour") or ak in ("enterGlamour", "exitGlamour"):
            action_to_form[ak] = "amethystDance"
        elif (
            ak.startswith(("brush", "rideBrush", "ink"))
            or ak in ("summonBrush", "dismissBrush")
        ) and "inkRealm" in (pet_json.get("forms") or {}):
            action_to_form[ak] = "inkRealm"
        else:
            action_to_form[ak] = "default"

    atlases = pet_json.get("atlases") or {}
    from PIL import Image

    atlas_meta: dict[str, dict[str, Any]] = {}
    pixel_ratio = pet_json.get("pixelRatio", 1)
    for akey, acfg in atlases.items():
        cell_w = int(acfg["cellWidth"])
        cell_h = int(acfg["cellHeight"])
        row_strips = acfg.get("rowStrips")
        if row_strips:
            strip_infos = []
            for fname in row_strips:
                sp = pack_dir / fname
                with Image.open(sp) as im:
                    w, h = im.size
                strip_infos.append({
                    "url": _rel_url(gallery_dir, sp),
                    "cols": max(1, w // cell_w),
                    "rows": max(1, h // cell_h),
                })
            atlas_meta[akey] = {
                "cellWidth": cell_w,
                "cellHeight": cell_h,
                "pixelRatio": pixel_ratio,
                "rowStrips": strip_infos,
                "cols": strip_infos[0]["cols"],
            }
        else:
            ap = pack_dir / acfg["path"]
            with Image.open(ap) as im:
                w, h = im.size
            atlas_meta[akey] = {
                "url": _rel_url(gallery_dir, ap),
                "cellWidth": cell_w,
                "cellHeight": cell_h,
                "pixelRatio": pixel_ratio,
                "cols": max(1, w // cell_w),
                "rows": max(1, h // cell_h),
                "rowStrips": None,
            }

    # Build deduplicated action cards (skip mirrored *Left actions in default grid)
    new_set = NEW_OR_REBUILT.get(pet_id, set())
    cards = []
    for ak, acfg in actions_raw.items():
        if acfg.get("mirrorOf") or (ak.endswith("Left") and (ak[:-4] + "Right") in actions_raw):
            continue
        role = acfg.get("role", "interaction")
        is_flight = (
            role in ("move", "burstMove")
            or "Takeoff" in ak or "takeoff" in ak
            or "Land" in ak or "land" in ak
            or "Burst" in ak or "burst" in ak
        )
        is_speak = "Speak" in ak or ak == "speak"
        is_new = ak in new_set

        frame_count = int(acfg["frameCount"])
        layers = acfg.get("layers") or []
        strips = []
        if layers:
            layer = layers[0]
            a = atlas_meta[layer["atlas"]]
            base_row = int(layer.get("row", 0))
            start_col = int(layer.get("startColumn", 0))
            cols = a["cols"]
            remaining = frame_count
            cur_row = base_row
            cur_col = start_col
            while remaining > 0:
                take = min(remaining, cols - cur_col)
                if a["rowStrips"] is not None:
                    st = a["rowStrips"][cur_row]
                    strips.append({
                        "url": st["url"],
                        "cellW": a["cellWidth"],
                        "cellH": a["cellHeight"],
                        "pr": a["pixelRatio"],
                        "cols": st["cols"],
                        "rows": st["rows"],
                        "row": 0,
                        "startCol": cur_col,
                        "count": take,
                    })
                else:
                    strips.append({
                        "url": a["url"],
                        "cellW": a["cellWidth"],
                        "cellH": a["cellHeight"],
                        "pr": a["pixelRatio"],
                        "cols": a["cols"],
                        "rows": a["rows"],
                        "row": cur_row,
                        "startCol": cur_col,
                        "count": take,
                    })
                remaining -= take
                cur_row += 1
                cur_col = 0

        frame_durs = acfg.get("frameDurations") or [int(acfg.get("frameMs", 42))] * frame_count
        total_ms = sum(frame_durs)
        vid_path = spec_videos.get(ak)
        audio_raw = acfg.get("audio")
        audio_file = audio_raw.get("path") if isinstance(audio_raw, dict) else audio_raw
        audio_url = _rel_url(gallery_dir, pack_dir / audio_file) if audio_file and (pack_dir / audio_file).is_file() else None

        is_wide = bool(strips and strips[0]["cellW"] > strips[0]["cellH"])
        cards.append({
            "key": ak,
            "label": acfg.get("label") or ak,
            "role": role,
            "form": action_to_form.get(ak, "default"),
            "frames": frame_count,
            "frameDurations": frame_durs,
            "totalMs": total_ms,
            "fps": round(frame_count / max(total_ms / 1000.0, 0.01), 1),
            "loop": bool(acfg.get("loop", False)),
            "isNew": is_new,
            "isWide": is_wide,
            "isFlight": is_flight,
            "isSpeak": is_speak,
            "strips": strips,
            "videoUrl": _rel_url(gallery_dir, vid_path) if vid_path else None,
            "videoName": vid_path.name if vid_path else None,
            "audioUrl": audio_url,
        })

    # Synthesize chained multi-act sequence preview cards when all steps share the same cell dimensions
    card_by_key = {c["key"]: c for c in cards}
    for seq_key, seq_cfg in (pet_json.get("sequences") or {}).items():
        steps = seq_cfg.get("steps") or []
        if len(steps) < 2:
            continue
        step_cards = [card_by_key.get(st.get("action", "")) for st in steps]
        if not all(step_cards):
            continue
        dims = {(c["strips"][0]["cellW"], c["strips"][0]["cellH"]) for c in step_cards if c and c.get("strips")}
        if len(dims) != 1:
            continue
        seq_strips: list[dict[str, Any]] = []
        seq_durs: list[int] = []
        for c in step_cards:
            assert c is not None
            seq_strips.extend(c["strips"])
            seq_durs.extend(c["frameDurations"])
        seq_frames = sum(c["frames"] for c in step_cards if c is not None)
        seq_total = sum(seq_durs)
        seq_vid = (VIDEO_MAP_SOURCES[pet_id][1] / "videos" / f"{pet_id}_{seq_key}_preview.mp4").resolve()
        cards.insert(0, {
            "key": f"seq_{seq_key}",
            "label": f"★ 连播：{seq_cfg.get('label') or seq_key}",
            "role": "interaction",
            "form": step_cards[0]["form"],
            "frames": seq_frames,
            "frameDurations": seq_durs,
            "totalMs": seq_total,
            "fps": round(seq_frames / max(seq_total / 1000.0, 0.01), 1),
            "loop": False,
            "isNew": True,
            "isWide": bool(seq_strips and seq_strips[0]["cellW"] > seq_strips[0]["cellH"]),
            "isFlight": False,
            "isSpeak": False,
            "strips": seq_strips,
            "videoUrl": _rel_url(gallery_dir, seq_vid) if seq_vid.is_file() else None,
            "videoName": seq_vid.name if seq_vid.is_file() else None,
            "audioUrl": None,
        })

    # Music pack (Songyu guzheng repertoire)
    music_tracks = []
    music_path = pack_dir / "music.json"
    if music_path.is_file():
        mdata = json.loads(music_path.read_text(encoding="utf-8"))
        for fkey, fcfg in (mdata.get("forms") or {}).items():
            for tr in (fcfg.get("tracks") or []):
                tp = pack_dir / tr["file"]
                if tp.is_file():
                    music_tracks.append({
                        "id": tr["id"],
                        "title": tr["title"],
                        "artist": tr.get("artist", ""),
                        "form": fkey,
                        "url": _rel_url(gallery_dir, tp),
                    })

    # Full official voice clips (all clips, zero truncation)
    voice_clips = []
    voice_path = pack_dir / "voice.json"
    if voice_path.is_file():
        vdata = json.loads(voice_path.read_text(encoding="utf-8"))
        for clip in (vdata.get("clips") or []):
            vp = pack_dir / clip["file"]
            if vp.is_file():
                triggers = clip.get("triggers") or ([clip["trigger"]] if clip.get("trigger") else [])
                forms = clip.get("forms") or ([clip["form"]] if clip.get("form") else [])
                actions = clip.get("actions") or ([clip["action"]] if clip.get("action") else [])
                voice_clips.append({
                    "id": clip["id"],
                    "text": clip.get("text", ""),
                    "category": clip.get("category", "interaction"),
                    "durationMs": int(clip.get("durationMs") or 0),
                    "triggers": triggers,
                    "forms": forms,
                    "actions": actions,
                    "url": _rel_url(gallery_dir, vp),
                })

    return {
        "id": pet_id,
        "name": pet_json.get("displayName") or pet_json.get("name") or pet_id,
        "description": pet_json.get("description") or "",
        "forms": forms_meta,
        "cards": cards,
        "musicTracks": music_tracks,
        "voiceClips": voice_clips,
        "stats": {
            "totalUnique": len(cards),
            "newOrRebuilt": sum(1 for c in cards if c["isNew"]),
            "wideSpells": sum(1 for c in cards if c["isWide"]),
            "flightsAndBursts": sum(1 for c in cards if c["isFlight"]),
            "musicCount": len(music_tracks),
            "voiceCount": len(voice_clips),
        },
    }


HTML_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>桌面灵伴 · 24fps 动画与审核视频免安装预览画廊</title>
<style>
:root {
  --bg: #0f1219;
  --surface: #171c26;
  --surface-2: #1f2634;
  --border: #2c3547;
  --text: #edf2f7;
  --muted: #9aa7bd;
  --accent: #7aa2ff;
  --accent-2: #58d6b8;
  --gold: #f5c363;
  --stage-bg: #141923;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: "Microsoft YaHei UI", "PingFang SC", system-ui, sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.5;
}
header.topbar {
  position: sticky;
  top: 0;
  z-index: 30;
  background: rgba(15, 18, 25, 0.92);
  backdrop-filter: blur(12px);
  border-bottom: 1px solid var(--border);
  padding: 14px 22px;
}
.header-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.brand {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.brand h1 {
  margin: 0;
  font-size: 18px;
  font-weight: 700;
  letter-spacing: 0.2px;
}
.brand p {
  margin: 0;
  font-size: 12px;
  color: var(--muted);
}
.pill-group {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}
button.pill {
  appearance: none;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  padding: 6px 12px;
  border-radius: 999px;
  font-size: 13px;
  cursor: pointer;
  transition: background .15s, border-color .15s, color .15s;
}
button.pill:hover { border-color: var(--accent); }
button.pill[aria-pressed="true"], button.pill.active {
  background: var(--accent);
  border-color: var(--accent);
  color: #0b101a;
  font-weight: 600;
}
button.pill.gold[aria-pressed="true"] {
  background: var(--gold);
  border-color: var(--gold);
  color: #191205;
}
.controls-bar {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid rgba(255,255,255,0.06);
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
  justify-content: space-between;
}
main {
  max-width: 1580px;
  margin: 0 auto;
  padding: 18px 22px 60px;
}
.banner-panel {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 14px 18px;
  margin-bottom: 18px;
}
.banner-panel h2 {
  margin: 0 0 8px;
  font-size: 15px;
  color: var(--gold);
}
.music-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(270px, 1fr));
  gap: 10px;
}
.music-item {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.music-item .title { font-weight: 600; font-size: 14px; }
.music-item .sub { font-size: 12px; color: var(--muted); }
.music-item audio { width: 100%; height: 32px; }
.voice-disclosure {
  margin-top: 10px;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--surface-2);
  padding: 0;
}
.voice-disclosure > summary {
  list-style: none;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 14px;
  cursor: pointer;
  font-size: 13px;
  font-weight: 600;
  color: var(--text);
}
.voice-disclosure > summary::-webkit-details-marker { display: none; }
.voice-disclosure > summary::before {
  content: "";
  inline-size: 0.7em;
  block-size: 0.7em;
  flex-shrink: 0;
  border-right: 2px solid currentColor;
  border-bottom: 2px solid currentColor;
  transform: rotate(-45deg);
}
.voice-disclosure[open] > summary::before {
  transform: rotate(45deg);
}
.voice-disclosure::details-content {
  interpolate-size: allow-keywords;
  overflow: clip;
  contain: layout;
}
.voice-disclosure:not([open])::details-content {
  block-size: 0;
}
@media (prefers-reduced-motion: no-preference) {
  .voice-disclosure > summary::before { transition: transform 0.2s; }
  .voice-disclosure::details-content {
    transition: block-size, content-visibility, display;
    transition-duration: 0.28s;
    transition-timing-function: ease-in-out;
    transition-behavior: allow-discrete;
  }
}
.voice-drawer-body {
  padding: 0 14px 14px;
  border-top: 1px solid var(--border);
}
.voice-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin: 10px 0;
}
.voice-player-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin: 8px 0 12px;
}
.voice-player-bar audio {
  flex: 1;
  min-width: 240px;
  height: 34px;
}
.voice-list {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 8px;
  max-height: 440px;
  overflow-y: auto;
  padding-right: 4px;
}
.voice-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 9px 11px;
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.voice-card.playing {
  border-color: var(--gold);
}
.voice-play-btn {
  align-self: flex-start;
  border: 1px solid var(--border);
  background: var(--surface-2);
  color: var(--text);
  border-radius: 999px;
  padding: 3px 10px;
  font-size: 12px;
  cursor: pointer;
}
.voice-play-btn:hover { border-color: var(--gold); }
.grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(276px, 1fr));
  gap: 16px;
}
.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}
.card.deferred {
  content-visibility: auto;
  contain-intrinsic-size: auto none auto 428px;
}
.card.is-new {
  border-color: rgba(245, 195, 99, 0.55);
}
.stage {
  position: relative;
  height: 328px;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  cursor: pointer;
}
body[data-backdrop="dark"] .stage { background: #131822; }
body[data-backdrop="light"] .stage { background: #f4f6fa; }
body[data-backdrop="checker"] .stage {
  background-color: #d8dee9;
  background-image:
    linear-gradient(45deg, #b8c0ce 25%, transparent 25%),
    linear-gradient(-45deg, #b8c0ce 25%, transparent 25%),
    linear-gradient(45deg, transparent 75%, #b8c0ce 75%),
    linear-gradient(-45deg, transparent 75%, #b8c0ce 75%);
  background-size: 20px 20px;
  background-position: 0 0, 0 10px, 10px -10px, -10px 0;
}
.sprite-viewport {
  position: relative;
  overflow: hidden;
  flex: 0 0 auto;
}
.sprite-viewport img {
  position: absolute;
  top: 0;
  left: 0;
  max-width: none;
  will-change: transform;
  user-select: none;
  pointer-events: none;
}
.stage video {
  width: 100%;
  height: 100%;
  object-fit: contain;
  background: #808389;
}
.badges {
  position: absolute;
  top: 8px;
  left: 8px;
  display: flex;
  gap: 5px;
  pointer-events: none;
}
.badge {
  font-size: 11px;
  padding: 2px 7px;
  border-radius: 999px;
  background: rgba(12, 16, 24, 0.78);
  color: #fff;
  border: 1px solid rgba(255,255,255,0.14);
}
.badge.new { background: rgba(245, 195, 99, 0.92); color: #1a1204; font-weight: 700; }
.badge.wide { background: linear-gradient(135deg, rgba(167, 139, 250, 0.95), rgba(244, 114, 182, 0.92)); color: #fff; font-weight: 700; }
.badge.flight { background: rgba(88, 214, 184, 0.9); color: #052019; font-weight: 600; }
@media (min-width: 720px) {
  .card.is-wide { grid-column: span 2; }
}
.card-body {
  padding: 11px 12px 12px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.card-title-row {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 8px;
}
.card-title { font-weight: 700; font-size: 14px; }
.card-key { font-size: 11px; color: var(--muted); font-family: ui-monospace, monospace; }
.card-meta {
  font-size: 12px;
  color: var(--muted);
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.card-actions {
  display: flex;
  gap: 6px;
  margin-top: 2px;
}
.card-actions button {
  flex: 1;
  border: 1px solid var(--border);
  background: var(--surface-2);
  color: var(--text);
  border-radius: 8px;
  padding: 5px 8px;
  font-size: 12px;
  cursor: pointer;
}
.card-actions button:hover { border-color: var(--accent); }
.card-actions button.active { background: rgba(122,162,255,0.2); border-color: var(--accent); color: #dbe7ff; }

/* Native Modal Dialog following Modern Web Guidance */
dialog#inspector {
  width: min(1160px, 95vw);
  max-height: 92vh;
  border: 1px solid var(--border);
  border-radius: 16px;
  background: var(--surface);
  color: var(--text);
  padding: 0;
  box-shadow: 0 24px 80px rgba(0, 0, 0, 0.65);
}
dialog#inspector:modal {
  overscroll-behavior: contain;
}
dialog#inspector::backdrop {
  background: rgba(5, 8, 14, 0.78);
  backdrop-filter: blur(6px);
  overflow: hidden;
  overscroll-behavior: contain;
}
dialog#inspector[open] {
  display: flex;
  flex-direction: column;
}
.dlg-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 14px 18px;
  border-bottom: 1px solid var(--border);
}
.dlg-head h1 { margin: 0; font-size: 17px; }
.dlg-body {
  padding: 16px 18px;
  overflow: auto;
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 16px;
}
@media (max-width: 820px) {
  .dlg-body { grid-template-columns: 1fr; }
}
.dlg-pane {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 12px;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}
.dlg-pane-title {
  padding: 8px 12px;
  font-size: 13px;
  font-weight: 600;
  border-bottom: 1px solid var(--border);
  display: flex;
  justify-content: space-between;
}
.dlg-stage {
  height: 460px;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
}
.dlg-stage.sprite-stage { position: relative; }
body[data-backdrop="dark"] .dlg-stage.sprite-stage { background: #131822; }
body[data-backdrop="light"] .dlg-stage.sprite-stage { background: #f4f6fa; }
body[data-backdrop="checker"] .dlg-stage.sprite-stage {
  background-color: #d8dee9;
  background-image:
    linear-gradient(45deg, #b8c0ce 25%, transparent 25%),
    linear-gradient(-45deg, #b8c0ce 25%, transparent 25%),
    linear-gradient(45deg, transparent 75%, #b8c0ce 75%),
    linear-gradient(-45deg, transparent 75%, #b8c0ce 75%);
  background-size: 20px 20px;
  background-position: 0 0, 0 10px, 10px -10px, -10px 0;
}
.dlg-stage video { width: 100%; height: 100%; object-fit: contain; background: #808389; }
.dlg-foot {
  padding: 12px 18px;
  border-top: 1px solid var(--border);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.muted { color: var(--muted); font-size: 12px; }
</style>
</head>
<body data-backdrop="light">
<header class="topbar">
  <div class="header-row">
    <div class="brand">
      <h1>桌面灵伴 · 24fps 动画与审核视频免安装预览画廊</h1>
      <p id="summary-line">免安装直接播放所有 24fps 透明抠图动画、Flow 审核原视频、42 首《凡人修仙传》内置曲库与南宫婉 1.0× 口型同步</p>
    </div>
    <div class="pill-group" id="pet-tabs" role="group" aria-label="选择角色"></div>
  </div>
  <div class="controls-bar">
    <div class="pill-group" id="filter-tabs" role="group" aria-label="筛选分类"></div>
    <div class="pill-group">
      <button type="button" class="pill" data-mode="sprite" aria-pressed="true">✨ 24fps 抠图动画</button>
      <button type="button" class="pill" data-mode="video" aria-pressed="false">🎬 审核原视频</button>
      <span class="muted">|</span>
      <button type="button" class="pill" data-bg="light" aria-pressed="true">☀️ 纯白底</button>
      <button type="button" class="pill" data-bg="dark" aria-pressed="false">🌙 暗底</button>
      <button type="button" class="pill" data-bg="checker" aria-pressed="false">🏁 棋盘格</button>
      <span class="muted">|</span>
      <button type="button" class="pill" id="btn-speed">1.0× 速</button>
      <button type="button" class="pill" id="btn-pause">⏸ 暂停</button>
    </div>
  </div>
</header>

<main>
  <section id="audio-banner" class="banner-panel" hidden></section>
  <section id="gallery-grid" class="grid" aria-live="polite"></section>
</main>

<dialog id="inspector" closedby="any" aria-labelledby="inspector-title">
  <div class="dlg-head">
    <h1 id="inspector-title">动作精检</h1>
    <form method="dialog"><button type="submit" class="pill" autofocus>关闭 (Esc)</button></form>
  </div>
  <div class="dlg-body">
    <div class="dlg-pane">
      <div class="dlg-pane-title">
        <span>✨ 24fps 透明抠图动画（实际打包图集）</span>
        <span id="dlg-frame-readout" class="muted">Frame 0/0</span>
      </div>
      <div id="dlg-sprite-stage" class="dlg-stage sprite-stage"></div>
    </div>
    <div class="dlg-pane">
      <div class="dlg-pane-title">
        <span>🎬 审核原视频（Google Flow）</span>
        <span id="dlg-video-name" class="muted"></span>
      </div>
      <div id="dlg-video-stage" class="dlg-stage"></div>
    </div>
  </div>
  <div class="dlg-foot">
    <div class="pill-group">
      <button type="button" class="pill" id="dlg-prev">◀ 上一帧</button>
      <button type="button" class="pill" id="dlg-playpause">⏸ 暂停</button>
      <button type="button" class="pill" id="dlg-next">下一帧 ▶</button>
      <button type="button" class="pill" id="dlg-speed">1.0× 速</button>
    </div>
    <div id="dlg-audio-wrap" class="pill-group"></div>
  </div>
</dialog>

<script id="gallery-data" type="application/json">__GALLERY_JSON__</script>
<script>
(() => {
  const DATA = JSON.parse(document.getElementById('gallery-data').textContent);
  let activePetId = DATA.pets[0]?.id || '';
  let activeFilter = 'new';
  let globalMode = 'sprite';
  let globalSpeed = 1.0;
  let globalPaused = false;
  const players = new Set();

  // SpritePlayer using pure CSS transform on rowStrips <img> (zero CORS issues on file:///)
  class SpritePlayer {
    constructor(host, card, maxHeight, maxWidth = 260) {
      this.host = host;
      this.card = card;
      this.maxHeight = maxHeight;
      this.frame = 0;
      this.accum = 0;
      this.visible = true;
      this.paused = false;
      this.speed = 1.0;
      this.segments = [];
      this.frameMap = [];

      const strips = card.strips || [];
      if (!strips.length) return;
      const cellW = strips[0].cellW;
      const cellH = strips[0].cellH;
      const scale = Math.min((maxHeight - 16) / cellH, maxWidth / cellW, 1.0);
      const dispW = Math.round(cellW * scale);
      const dispH = Math.round(cellH * scale);

      const vp = document.createElement('div');
      vp.className = 'sprite-viewport';
      vp.style.width = dispW + 'px';
      vp.style.height = dispH + 'px';

      const imgByUrl = new Map();
      let stripOrd = 0;
      for (const st of strips) {
        let img = imgByUrl.get(st.url);
        if (!img) {
          img = document.createElement('img');
          img.src = st.url;
          if (stripOrd === 0) {
            img.loading = 'eager';
            if (card.key === 'seq_reincarnationGrandFinale' || card.key === 'seq_nascentSoulFinale') {
              img.fetchPriority = 'high';
            }
          } else {
            img.loading = 'lazy';
            img.fetchPriority = 'low';
          }
          img.decoding = 'async';
          img.style.width = Math.round(st.cols * st.cellW * scale) + 'px';
          img.style.height = Math.round(st.rows * st.cellH * scale) + 'px';
          img.style.display = stripOrd === 0 ? 'block' : 'none';
          vp.appendChild(img);
          imgByUrl.set(st.url, img);
          stripOrd++;
        }
        for (let i = 0; i < st.count; i++) {
          this.frameMap.push({
            img,
            x: -Math.round((st.startCol + i) * st.cellW * scale),
            y: -Math.round(st.row * st.cellH * scale),
          });
        }
      }
      this.imgs = [...imgByUrl.values()];
      this.host.replaceChildren(vp);
      this.renderFrame(0);
    }

    renderFrame(idx) {
      if (!this.frameMap.length) return;
      this.frame = ((idx % this.frameMap.length) + this.frameMap.length) % this.frameMap.length;
      const cur = this.frameMap[this.frame];
      // Pre-warm the next upcoming strip ~12 frames ahead so strip boundaries never flash blank
      const ahead = this.frameMap[(this.frame + 12) % this.frameMap.length];
      if (ahead && ahead.img !== cur.img && ahead.img.loading === 'lazy') {
        ahead.img.loading = 'eager';
        if (ahead.img.decode) ahead.img.decode().catch(() => {});
      }
      if (!cur.img.complete || !cur.img.naturalWidth) {
        if (cur.img.loading === 'lazy') cur.img.loading = 'eager';
        return;
      }
      for (const img of this.imgs) {
        img.style.display = img === cur.img ? 'block' : 'none';
      }
      cur.img.style.transform = `translate3d(${cur.x}px, ${cur.y}px, 0)`;
    }

    tick(dtMs) {
      if (!this.visible || this.paused || globalPaused || !this.frameMap.length) return;
      const durs = this.card.frameDurations;
      this.accum += dtMs * globalSpeed * this.speed;
      let dur = durs[this.frame] || 42;
      while (this.accum >= dur) {
        this.accum -= dur;
        this.frame = (this.frame + 1) % this.frameMap.length;
        dur = durs[this.frame] || 42;
      }
      this.renderFrame(this.frame);
    }
  }

  // Unified rAF loop
  let lastTs = performance.now();
  let dlgPlayer = null;
  function raf(ts) {
    const dt = Math.min(100, ts - lastTs);
    lastTs = ts;
    for (const p of players) p.tick(dt);
    if (dlgPlayer && inspector.open) {
      dlgPlayer.tick(dt);
      dlgReadout.textContent = `Frame ${dlgPlayer.frame + 1}/${dlgPlayer.frameMap.length} (${dlgPlayer.card.totalMs}ms · ${dlgPlayer.card.fps}fps)`;
    }
    requestAnimationFrame(raf);
  }
  requestAnimationFrame(raf);

  // Fallback IntersectionObserver when content-visibility is unsupported
  const cvSupported = 'contentVisibility' in document.documentElement.style;
  const ioFallback = !cvSupported ? new IntersectionObserver((entries) => {
    for (const e of entries) {
      const p = e.target._spritePlayer;
      if (p) p.visible = e.isIntersecting;
      const v = e.target.querySelector('video');
      if (v) { if (e.isIntersecting) v.play().catch(()=>{}); else v.pause(); }
    }
  }, { rootMargin: '200px' }) : null;

  const petTabs = document.getElementById('pet-tabs');
  const filterTabs = document.getElementById('filter-tabs');
  const grid = document.getElementById('gallery-grid');
  const audioBanner = document.getElementById('audio-banner');
  const inspector = document.getElementById('inspector');
  const dlgTitle = document.getElementById('inspector-title');
  const dlgSpriteStage = document.getElementById('dlg-sprite-stage');
  const dlgVideoStage = document.getElementById('dlg-video-stage');
  const dlgReadout = document.getElementById('dlg-frame-readout');
  const dlgVideoName = document.getElementById('dlg-video-name');
  const dlgAudioWrap = document.getElementById('dlg-audio-wrap');

  // Light-dismiss fallback when <dialog closedby> is missing
  if (!('closedBy' in HTMLDialogElement.prototype)) {
    const outside = (e, d) => {
      const r = d.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let downOut = false;
    inspector.addEventListener('pointerdown', (e) => { downOut = outside(e, inspector); });
    inspector.addEventListener('pointerup', (e) => { if (downOut && outside(e, inspector)) inspector.close(); });
  }
  inspector.addEventListener('close', () => {
    inspector.returnValue = '';
    dlgPlayer = null;
    dlgVideoStage.replaceChildren();
    dlgAudioWrap.replaceChildren();
  });

  function openInspector(card) {
    dlgTitle.textContent = `${card.label} (${card.key}) · 形态: ${card.form}`;
    dlgSpriteStage.replaceChildren();
    dlgPlayer = new SpritePlayer(dlgSpriteStage, card, 450, 560);
    dlgPlayer.speed = 1.0;

    dlgVideoStage.replaceChildren();
    if (card.videoUrl) {
      const v = document.createElement('video');
      v.src = card.videoUrl;
      v.controls = true;
      v.loop = true;
      v.autoplay = true;
      v.muted = true;
      v.playsInline = true;
      dlgVideoStage.appendChild(v);
      dlgVideoName.textContent = card.videoName || '';
    } else {
      dlgVideoStage.innerHTML = '<span class="muted">此动作无独立原视频</span>';
      dlgVideoName.textContent = '';
    }

    dlgAudioWrap.replaceChildren();
    if (card.audioUrl) {
      const a = document.createElement('audio');
      a.src = card.audioUrl;
      a.controls = true;
      dlgAudioWrap.appendChild(a);
    }
    inspector.showModal();
  }

  document.getElementById('dlg-prev').onclick = () => {
    if (!dlgPlayer) return;
    dlgPlayer.paused = true;
    dlgPlayer.renderFrame(dlgPlayer.frame - 1);
  };
  document.getElementById('dlg-next').onclick = () => {
    if (!dlgPlayer) return;
    dlgPlayer.paused = true;
    dlgPlayer.renderFrame(dlgPlayer.frame + 1);
  };
  document.getElementById('dlg-playpause').onclick = (e) => {
    if (!dlgPlayer) return;
    dlgPlayer.paused = !dlgPlayer.paused;
    e.target.textContent = dlgPlayer.paused ? '▶ 继续' : '⏸ 暂停';
  };
  document.getElementById('dlg-speed').onclick = (e) => {
    if (!dlgPlayer) return;
    dlgPlayer.speed = dlgPlayer.speed === 1.0 ? 0.5 : 1.0;
    e.target.textContent = dlgPlayer.speed.toFixed(1) + '× 速';
  };

  function getPet() {
    return DATA.pets.find(p => p.id === activePetId) || DATA.pets[0];
  }

  function renderPetTabs() {
    petTabs.replaceChildren();
    for (const pet of DATA.pets) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'pill';
      b.textContent = `${pet.name} (${pet.stats.newOrRebuilt}新 / ${pet.stats.totalUnique}总)`;
      b.setAttribute('aria-pressed', String(pet.id === activePetId));
      b.onclick = () => { activePetId = pet.id; activeFilter = 'new'; renderAll(); };
      petTabs.appendChild(b);
    }
    if (DATA.builtinMusic && DATA.builtinMusic.length) {
      const mb = document.createElement('button');
      mb.type = 'button';
      mb.className = 'pill gold';
      mb.textContent = `🎵 凡人曲库 (${DATA.builtinMusic.length}首)`;
      mb.setAttribute('aria-pressed', String(activePetId === '__music__'));
      mb.onclick = () => { activePetId = '__music__'; activeFilter = 'all'; renderAll(); };
      petTabs.appendChild(mb);
    }
  }

  function renderFilters(pet) {
    filterTabs.replaceChildren();
    if (activePetId === '__music__') {
      const all = DATA.builtinMusic || [];
      const vocals = all.filter(t => t.category === 'vocal');
      const osts = all.filter(t => t.category !== 'vocal');
      const defs = [
        { key: 'all', label: `全部曲目 (${all.length})`, cls: 'gold' },
        { key: 'vocal', label: `🎤 主题曲/人声 (${vocals.length})` },
        { key: 'ost', label: `🎻 原声配乐 OST (${osts.length})` },
      ];
      for (const f of defs) {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'pill' + (f.cls ? ' ' + f.cls : '');
        b.textContent = f.label;
        b.setAttribute('aria-pressed', String(activeFilter === f.key));
        b.onclick = () => { activeFilter = f.key; renderAll(); };
        filterTabs.appendChild(b);
      }
      return;
    }
    const defs = [
      { key: 'new', label: `⭐ 本次新增/重做 (${pet.stats.newOrRebuilt})`, cls: 'gold' },
      ...(pet.stats.wideSpells ? [{ key: 'wide', label: `✨ 16:9 宽画幅元婴大招 (${pet.stats.wideSpells})`, cls: 'gold' }] : []),
      { key: 'flight', label: `✈️ 飞行与遁光 (${pet.stats.flightsAndBursts})` },
      { key: 'all', label: `全部动作 (${pet.stats.totalUnique})` },
      ...pet.forms.map(f => ({ key: 'form:' + f.key, label: f.label })),
    ];
    for (const f of defs) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'pill' + (f.cls ? ' ' + f.cls : '');
      b.textContent = f.label;
      b.setAttribute('aria-pressed', String(activeFilter === f.key));
      b.onclick = () => { activeFilter = f.key; renderGrid(pet); renderFilters(pet); };
      filterTabs.appendChild(b);
    }
  }

  function fmtDur(ms) {
    if (!ms) return '';
    const sec = Math.floor(ms / 1000);
    return `${String(Math.floor(sec / 60)).padStart(2, '0')}:${String(sec % 60).padStart(2, '0')}`;
  }

  function renderAudioBanner(pet) {
    const builtin = DATA.builtinMusic || [];
    if (activePetId === '__music__') {
      audioBanner.hidden = false;
      const list = activeFilter === 'vocal'
        ? builtin.filter(t => t.category === 'vocal')
        : activeFilter === 'ost'
          ? builtin.filter(t => t.category !== 'vocal')
          : builtin;
      audioBanner.innerHTML = `
        <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;margin-bottom:12px">
          <h2 style="margin:0">🎵 软件内置《凡人修仙传》完整曲库（${builtin.length} 首：11 首主题曲 + 31 首原声配乐 · 全角色随时点播 / 宋玉抚琴自动随机播放 / 支持导入本地歌曲）</h2>
          <button type="button" class="pill gold" id="btn-rand-rmji">🎲 随机试听一首</button>
        </div>
        <div id="rmji-now-playing" style="margin-bottom:12px;display:flex;flex-wrap:wrap;align-items:center;gap:10px">
          <span class="muted" id="rmji-track-label">点击下方任意曲目或「随机试听一首」开始播放</span>
          <audio id="rmji-master-audio" controls style="flex:1;min-width:260px;height:36px"></audio>
        </div>
        <div class="music-grid"></div>`;
      const audioEl = audioBanner.querySelector('#rmji-master-audio');
      const labelEl = audioBanner.querySelector('#rmji-track-label');
      const playItem = (tr) => {
        audioEl.src = tr.url;
        audioEl.play().catch(()=>{});
        labelEl.textContent = `♪ 正在播放：《${tr.title}》 — ${tr.artist} (${fmtDur(tr.durationMs)})`;
      };
      audioBanner.querySelector('#btn-rand-rmji').onclick = () => {
        if (!list.length) return;
        playItem(list[Math.floor(Math.random() * list.length)]);
      };
      audioEl.onended = () => {
        if (list.length) playItem(list[Math.floor(Math.random() * list.length)]);
      };
      const mg = audioBanner.querySelector('.music-grid');
      for (const tr of list) {
        const div = document.createElement('div');
        div.className = 'music-item';
        const tag = tr.category === 'vocal' ? '主题曲' : '原声 OST';
        div.innerHTML = `<div style="display:flex;justify-content:space-between;gap:6px;align-items:baseline">
            <span class="title">《${tr.title}》</span>
            <span class="sub">${tag} · ${fmtDur(tr.durationMs)}</span>
          </div>
          <div class="sub">${tr.artist}</div>
          <button type="button" class="pill" style="align-self:flex-start;padding:4px 10px;font-size:12px">▶ 试听</button>`;
        div.querySelector('button').onclick = () => playItem(tr);
        mg.appendChild(div);
      }
      return;
    }
    audioBanner.innerHTML = '';
    let hasContent = false;
    if (pet.id === 'songyu' && builtin.length) {
      hasContent = true;
      const musicSec = document.createElement('div');
      musicSec.style.marginBottom = (pet.voiceClips && pet.voiceClips.length) ? '14px' : '0';
      musicSec.innerHTML = `
        <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px">
          <div>
            <h2 style="margin:0 0 4px">🎵 宋玉 · 大殿抚古筝态联动《凡人修仙传》内置曲库（${builtin.length} 首）</h2>
            <p class="muted" style="margin:0">软件中进入抚古筝态或触发任意抚琴动作时，会自动从内置 ${builtin.length} 首凡人原声与用户导入歌曲中随机挑一首演奏；也可在任意角色随时点播。</p>
          </div>
          <div class="pill-group">
            <button type="button" class="pill gold" id="btn-sy-rand">🎲 随机伴奏一首</button>
            <button type="button" class="pill" id="btn-sy-all-music">查看全部 ${builtin.length} 首 →</button>
          </div>
        </div>
        <div style="margin-top:8px;display:flex;flex-wrap:wrap;align-items:center;gap:10px">
          <span class="muted" id="sy-track-label">点击「随机伴奏一首」边看宋玉抚琴边听凡人配乐</span>
          <audio id="sy-audio" controls style="flex:1;min-width:260px;height:34px"></audio>
        </div>`;
      audioBanner.appendChild(musicSec);
      const audioEl = musicSec.querySelector('#sy-audio');
      const labelEl = musicSec.querySelector('#sy-track-label');
      const playRand = () => {
        const tr = builtin[Math.floor(Math.random() * builtin.length)];
        audioEl.src = tr.url;
        audioEl.play().catch(()=>{});
        labelEl.textContent = `♪ 正在伴奏：《${tr.title}》 — ${tr.artist} (${fmtDur(tr.durationMs)})`;
      };
      musicSec.querySelector('#btn-sy-rand').onclick = playRand;
      musicSec.querySelector('#btn-sy-all-music').onclick = () => {
        activePetId = '__music__'; activeFilter = 'all'; renderAll();
      };
      audioEl.onended = playRand;
    }
    if (pet.voiceClips && pet.voiceClips.length) {
      hasContent = true;
      const catNames = {
        all: '全部语音',
        magic_alert: '元婴斗法 / 警戒',
        playful: '灵动娇嗔 / 趣语',
        leisure: '日常闲谈',
        encourage: '暖心鼓励 / 关切',
        greeting: '问候开场',
        click: '轻点互动',
        farewell: '约定告别',
        alert: '宗门警戒',
        care: '温婉关切',
        story: '剧情台词',
        tease: '灵动打趣',
        combat: '斗法警戒',
      };
      const catCounts = new Map();
      for (const vc of pet.voiceClips) {
        const c = vc.category || 'interaction';
        catCounts.set(c, (catCounts.get(c) || 0) + 1);
      }
      const isNgw = pet.id === 'nangongwan3d';
      const titleHtml = isNgw
        ? `🗣️ 南宫婉 · ${pet.voiceClips.length} 条《凡人修仙传》动画原片官方语音（100% 原声母带 + 1.0× 口型同步）`
        : `🗣️ ${pet.name} · ${pet.voiceClips.length} 条《凡人修仙传》动画原片官方语音（100% 原声盲听质检）`;
      const descText = isNgw
        ? '全部取材自《凡人修仙传》动画正片（Ep 9–197），零合成/零 TTS，48kHz -16 LUFS 母带处理；点击下方展开即可按分类逐条试听或随机连播。'
        : '全部取材自《凡人修仙传》动画正片原声，零合成/零 TTS，逐条经独立盲听质检无截尾无串音；点击下方展开即可按分类试听。';

      const voiceSec = document.createElement('div');
      if (pet.id === 'songyu' && builtin.length) {
        voiceSec.style.cssText = 'border-top:1px solid var(--border);padding-top:12px;';
      }
      voiceSec.innerHTML = `
        <h2 style="margin:0 0 4px">${titleHtml}</h2>
        <p class="muted" style="margin:0">${descText}</p>
        <details class="voice-disclosure">
          <summary>展开/收起全部 ${pet.voiceClips.length} 条官方原声台词（支持分类筛选与随机试听）</summary>
          <div class="voice-drawer-body">
            <div class="voice-toolbar">
              <div class="pill-group" id="voice-cat-tabs" role="group" aria-label="语音分类"></div>
              <button type="button" class="pill gold" id="btn-rand-voice">🎲 随机试听一句</button>
            </div>
            <div class="voice-player-bar">
              <span class="muted" id="voice-now-label">点击下方任意台词的「▶ 试听」立即播放</span>
              <audio id="voice-master-audio" controls></audio>
            </div>
            <div class="voice-list" id="voice-list"></div>
          </div>
        </details>`;
      audioBanner.appendChild(voiceSec);

      const catTabs = voiceSec.querySelector('#voice-cat-tabs');
      const vList = voiceSec.querySelector('#voice-list');
      const vAudio = voiceSec.querySelector('#voice-master-audio');
      const vLabel = voiceSec.querySelector('#voice-now-label');
      let vCat = 'all';
      let activeCardEl = null;

      const playClip = (vc, cardEl) => {
        if (activeCardEl) activeCardEl.classList.remove('playing');
        activeCardEl = cardEl || null;
        if (activeCardEl) activeCardEl.classList.add('playing');
        vAudio.src = vc.url;
        vAudio.play().catch(() => {});
        const durSec = vc.durationMs ? (vc.durationMs / 1000).toFixed(1) + 's' : '';
        vLabel.textContent = `♪ ${vc.text || vc.id} ${durSec ? '(' + durSec + ')' : ''}`;
      };

      const renderVoiceList = () => {
        vList.replaceChildren();
        const items = vCat === 'all' ? pet.voiceClips : pet.voiceClips.filter(c => (c.category || 'interaction') === vCat);
        for (const vc of items) {
          const card = document.createElement('div');
          card.className = 'voice-card';
          const catLabel = catNames[vc.category] || vc.category || '互动';
          const formStr = (vc.forms && vc.forms.length) ? vc.forms.join('/') : '全形态';
          const actStr = (vc.actions && vc.actions.length) ? ' · 绑定: ' + vc.actions.slice(0, 2).join(', ') : '';
          const durStr = vc.durationMs ? ` · ${(vc.durationMs / 1000).toFixed(1)}s` : '';
          const tEl = document.createElement('div');
          tEl.className = 'title';
          tEl.textContent = vc.text || vc.id;
          const sEl = document.createElement('div');
          sEl.className = 'sub';
          sEl.textContent = `${catLabel} · ${formStr}${durStr}${actStr}`;
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'voice-play-btn';
          btn.textContent = '▶ 试听';
          btn.addEventListener('click', () => playClip(vc, card));
          card.append(tEl, sEl, btn);
          vList.appendChild(card);
        }
      };

      const renderCatTabs = () => {
        catTabs.replaceChildren();
        const cats = [['all', pet.voiceClips.length], ...[...catCounts.entries()].sort((a, b) => b[1] - a[1])];
        for (const [ck, cnt] of cats) {
          const b = document.createElement('button');
          b.type = 'button';
          b.className = 'pill';
          b.textContent = `${catNames[ck] || ck} (${cnt})`;
          b.setAttribute('aria-pressed', String(vCat === ck));
          b.addEventListener('click', () => { vCat = ck; renderCatTabs(); renderVoiceList(); });
          catTabs.appendChild(b);
        }
      };

      voiceSec.querySelector('#btn-rand-voice').addEventListener('click', () => {
        const items = vCat === 'all' ? pet.voiceClips : pet.voiceClips.filter(c => (c.category || 'interaction') === vCat);
        if (items.length) playClip(items[Math.floor(Math.random() * items.length)], null);
      });
      renderCatTabs();
      renderVoiceList();
    }
    audioBanner.hidden = !hasContent;
  }

  function renderGrid(pet) {
    players.clear();
    grid.replaceChildren();
    const filtered = pet.cards.filter(c => {
      if (activeFilter === 'new') return c.isNew;
      if (activeFilter === 'wide') return c.isWide;
      if (activeFilter === 'flight') return c.isFlight;
      if (activeFilter.startsWith('form:')) return c.form === activeFilter.slice(5);
      return true;
    });

    filtered.forEach((card, idx) => {
      const el = document.createElement('article');
      // Only defer cards below the initial fold (Modern Web Guidance)
      el.className = 'card' + (card.isNew ? ' is-new' : '') + (card.isWide ? ' is-wide' : '') + (idx >= 8 ? ' deferred' : '');

      const stage = document.createElement('div');
      stage.className = 'stage';
      stage.title = '点击打开原视频 × 24fps 抠图动画并排精检';
      stage.onclick = () => openInspector(card);

      const contentHost = document.createElement('div');
      contentHost.style.cssText = 'width:100%;height:100%;display:flex;align-items:center;justify-content:center;';
      stage.appendChild(contentHost);

      const badges = document.createElement('div');
      badges.className = 'badges';
      if (card.isNew) badges.innerHTML += '<span class="badge new">本次新增/重做</span>';
      if (card.isWide) badges.innerHTML += '<span class="badge wide">16:9 宽画幅元婴大招</span>';
      if (card.isFlight) badges.innerHTML += '<span class="badge flight">飞行/遁光</span>';
      if (card.isSpeak) badges.innerHTML += '<span class="badge flight">1.0×口型修复</span>';
      stage.appendChild(badges);

      let cardMode = globalMode;
      const mountMode = (m) => {
        cardMode = m;
        if (el._spritePlayer) {
          players.delete(el._spritePlayer);
          el._spritePlayer = null;
        }
        if (m === 'video' && card.videoUrl) {
          const v = document.createElement('video');
          v.src = card.videoUrl;
          v.loop = true;
          v.muted = true;
          v.autoplay = true;
          v.playsInline = true;
          v.controls = true;
          v.onclick = (e) => e.stopPropagation();
          contentHost.replaceChildren(v);
        } else {
          const sp = new SpritePlayer(contentHost, card, 320, card.isWide ? 540 : 260);
          el._spritePlayer = sp;
          players.add(sp);
        }
      };

      const body = document.createElement('div');
      body.className = 'card-body';
      body.innerHTML = `
        <div class="card-title-row">
          <span class="card-title">${card.label}</span>
          <span class="card-key">${card.key}</span>
        </div>
        <div class="card-meta">
          <span>形态: ${card.form} · ${card.frames}帧 (${(card.totalMs/1000).toFixed(2)}s · ${card.fps}fps)</span>
        </div>
      `;
      const actRow = document.createElement('div');
      actRow.className = 'card-actions';
      const bSprite = document.createElement('button');
      bSprite.type = 'button';
      bSprite.textContent = '✨ 24fps动画';
      const bVideo = document.createElement('button');
      bVideo.type = 'button';
      bVideo.textContent = '🎬 原视频';
      bVideo.disabled = !card.videoUrl;
      const bInspect = document.createElement('button');
      bInspect.type = 'button';
      bInspect.textContent = '🔍 并排精检';

      const syncBtns = () => {
        bSprite.classList.toggle('active', cardMode === 'sprite');
        bVideo.classList.toggle('active', cardMode === 'video');
      };
      bSprite.onclick = () => { mountMode('sprite'); syncBtns(); };
      bVideo.onclick = () => { mountMode('video'); syncBtns(); };
      bInspect.onclick = () => openInspector(card);

      actRow.append(bSprite, bVideo, bInspect);
      body.appendChild(actRow);
      el.append(stage, body);

      // Pause off-screen rendering via contentvisibilityautostatechange (or IO fallback)
      if (cvSupported && idx >= 8) {
        el.addEventListener('contentvisibilityautostatechange', (ev) => {
          if (el._spritePlayer) el._spritePlayer.visible = !ev.skipped;
          const v = el.querySelector('video');
          if (v) { if (ev.skipped) v.pause(); else v.play().catch(()=>{}); }
        });
      } else if (ioFallback) {
        ioFallback.observe(el);
      }

      grid.appendChild(el);
      mountMode(globalMode);
      syncBtns();
    });
  }

  function renderAll() {
    const pet = getPet();
    renderPetTabs();
    renderFilters(pet);
    renderAudioBanner(pet);
    if (activePetId === '__music__') {
      players.clear();
      grid.replaceChildren();
    } else {
      renderGrid(pet);
    }
  }

  document.querySelectorAll('[data-mode]').forEach(btn => {
    btn.onclick = () => {
      globalMode = btn.dataset.mode;
      document.querySelectorAll('[data-mode]').forEach(b => b.setAttribute('aria-pressed', String(b === btn)));
      renderGrid(getPet());
    };
  });
  document.querySelectorAll('[data-bg]').forEach(btn => {
    btn.onclick = () => {
      document.body.dataset.backdrop = btn.dataset.bg;
      document.querySelectorAll('[data-bg]').forEach(b => b.setAttribute('aria-pressed', String(b === btn)));
    };
  });
  document.getElementById('btn-speed').onclick = (e) => {
    globalSpeed = globalSpeed === 1.0 ? 0.5 : 1.0;
    e.target.textContent = globalSpeed.toFixed(1) + '× 速';
  };
  document.getElementById('btn-pause').onclick = (e) => {
    globalPaused = !globalPaused;
    e.target.textContent = globalPaused ? '▶ 继续' : '⏸ 暂停';
    document.querySelectorAll('.stage video').forEach(v => globalPaused ? v.pause() : v.play().catch(()=>{}));
  };

  renderAll();
})();
</script>
</body>
</html>
"""


def build_gallery(pack_dirs: dict[str, Path], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    pets = []
    for pet_id, pdir in pack_dirs.items():
        if not (pdir / "pet.json").is_file():
            raise FileNotFoundError(f"Missing pet.json in {pdir}")
        pets.append(_collect_pet(pet_id, pdir, out_dir))
    payload = {"pets": pets, "builtinMusic": _load_builtin_music(out_dir)}
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html_out = HTML_TEMPLATE.replace("__GALLERY_JSON__", safe_json)
    index_path = out_dir / "index.html"
    index_path.write_text(html_out, encoding="utf-8")
    return index_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Build standalone playable HTML review gallery")
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "work/review-gallery")
    parser.add_argument("--nangongwan3d", type=Path, default=None)
    parser.add_argument("--songyu", type=Path, default=None)
    parser.add_argument("--ziling", type=Path, default=None)
    parser.add_argument("--mazhimo", type=Path, default=None)
    args = parser.parse_args()
    pack_dirs: dict[str, Path] = {}
    for pid in ("mazhimo", "nangongwan3d", "songyu", "ziling"):
        p = getattr(args, pid)
        if p is not None:
            pack_dirs[pid] = p
    if not pack_dirs:
        parser.error("Provide at least one pet pack directory (e.g. --mazhimo <dir>)")
    idx = build_gallery(pack_dirs, args.out)
    print(f"Review gallery generated: {idx}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
