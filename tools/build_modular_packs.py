"""Build and validate modular on-demand resource packs:
1. Lean 24fps HD base character pack for nangongwan3d (strips 16:9 wide spells)
2. Standalone 16:9 widescreen spell addon pack (nangongwan3d / wide-spells)
3. Standalone official RMJI 42-track music pack (rmji-ost)
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from jsonschema import Draft202012Validator  # noqa: E402

from shiyi_desktop_pet.animation_catalog import AnimationCatalog  # noqa: E402
from shiyi_desktop_pet.music_pack import load_installed_music_packs  # noqa: E402
from shiyi_desktop_pet.pet_registry import PetRegistry  # noqa: E402


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(256 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _zip_dir(source_dir: Path, root_name: str, zip_path: Path) -> tuple[str, int]:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = zip_path.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_STORED) as zf:
        for file_path in sorted(source_dir.iterdir(), key=lambda p: p.name.lower()):
            if not file_path.is_file() or file_path.name == ".pack-receipt.json":
                continue
            # Compress JSON manifests; WebP / M4A / WAV are already compressed or fast-streamed
            comp = zipfile.ZIP_DEFLATED if file_path.suffix.lower() in {".json", ".txt", ".wav"} else zipfile.ZIP_STORED
            zf.write(file_path, f"{root_name}/{file_path.name}", compress_type=comp)
    tmp.replace(zip_path)
    return _sha256_file(zip_path), zip_path.stat().st_size


def build_nangongwan_modular(source_dir: Path) -> dict[str, object]:
    pet = json.loads((source_dir / "pet.json").read_text(encoding="utf-8"))
    voice = json.loads((source_dir / "voice.json").read_text(encoding="utf-8"))

    wide_atlas_keys = {k for k, v in pet["atlases"].items() if int(v.get("cellWidth", 0)) > 1000}
    wide_action_keys = {
        ak
        for ak, av in pet["actions"].items()
        if any(layer.get("atlas") in wide_atlas_keys for layer in av.get("layers", []))
    }
    assert wide_atlas_keys and wide_action_keys, "No wide atlases/actions found to split"

    base_pet = json.loads(json.dumps(pet))
    for k in wide_atlas_keys:
        base_pet["atlases"].pop(k, None)
    for ak in wide_action_keys:
        base_pet["actions"].pop(ak, None)

    form_additions: dict[str, dict[str, list[str]]] = {}
    for fk, fv in base_pet.get("forms", {}).items():
        ia = fv.get("interactionActions", [])
        wide_in_form = [a for a in ia if a in wide_action_keys]
        if wide_in_form:
            fv["interactionActions"] = [a for a in ia if a not in wide_action_keys]
            form_additions[fk] = {"interactionActions": wide_in_form}
        if fv.get("representativeAction") in wide_action_keys:
            non_speaking = [a for a in fv.get("interactionActions", []) if a != fv.get("speakingAction")]
            fv["representativeAction"] = non_speaking[0] if non_speaking else fv["idleAction"]

    transformation_additions: dict[str, dict[str, list[dict]]] = {}
    for tk, tv in base_pet.get("transformations", {}).items():
        res = tv.get("residentActions", [])
        wide_res = [r for r in res if r.get("action") in wide_action_keys]
        if wide_res:
            tv["residentActions"] = [r for r in res if r.get("action") not in wide_action_keys]
            transformation_additions[tk] = {"residentActions": wide_res}

    if isinstance(base_pet.get("digitShortcuts"), dict):
        base_pet["digitShortcuts"] = {
            d: a for d, a in base_pet["digitShortcuts"].items() if a not in wide_action_keys
        }

    addon_sequences: dict[str, dict] = {}
    base_sequences: dict[str, dict] = {}
    for sk, sv in pet.get("sequences", {}).items():
        step_acts = [s.get("action") for s in sv.get("steps", [])]
        if any(a in wide_action_keys for a in step_acts):
            addon_sequences[sk] = sv
            # Keep a lean base ringSortie without ringInferno if possible
            if sk == "ringSortie":
                lean_steps = [s for s in sv["steps"] if s.get("action") not in wide_action_keys]
                if lean_steps:
                    base_sequences[sk] = {**sv, "steps": lean_steps}
        else:
            base_sequences[sk] = sv
    base_pet["sequences"] = base_sequences

    # Split voice action bindings for wide actions cleanly into addon.json
    base_voice = json.loads(json.dumps(voice))
    voice_action_bindings: dict[str, list[str]] = {}
    for clip in base_voice.get("clips", []):
        acts = clip.get("actions")
        if isinstance(acts, list):
            wide_hits = [a for a in acts if a in wide_action_keys]
            if wide_hits:
                voice_action_bindings[clip["id"]] = wide_hits
                kept = [a for a in acts if a not in wide_action_keys]
                if kept:
                    clip["actions"] = kept
                else:
                    clip.pop("actions", None)

    addon_manifest = {
        "schemaVersion": 1,
        "petId": "nangongwan3d",
        "addonId": "wide-spells",
        "displayName": "16:9 横幅大招扩展包",
        "description": "收录南宫婉 8 个全屏 16:9 宽幅大招与三幕电影级《轮回神光》演出（1680×945 @ 24fps + 原片配音绑定），按需下载即可解锁。",
        "category": "wide-spells",
        "version": "1.0.0",
        "pixelRatio": pet.get("pixelRatio", 2.0),
        "atlases": {k: pet["atlases"][k] for k in sorted(wide_atlas_keys)},
        "actions": {k: pet["actions"][k] for k in sorted(wide_action_keys)},
        "formAdditions": form_additions,
        "transformationAdditions": transformation_additions,
        "sequences": addon_sequences,
        "voiceActionBindings": voice_action_bindings,
    }

    # Collect referenced files for base vs addon
    def _referenced_files(atlases_map: dict, actions_map: dict) -> set[str]:
        files: set[str] = set()
        for a in atlases_map.values():
            files.add(a["path"])
            for s in a.get("rowStrips", []):
                files.add(s)
        for act in actions_map.values():
            aud = act.get("audio")
            if aud:
                files.add(aud)
        return files

    base_files = _referenced_files(base_pet["atlases"], base_pet["actions"])
    for clip in base_voice.get("clips", []):
        base_files.add(f"voice_{clip['id']}.wav")
    addon_files = _referenced_files(addon_manifest["atlases"], addon_manifest["actions"])

    base_stage = REPO_ROOT / "work" / "modular-staging" / "hd-packs" / "nangongwan3d"
    addon_stage = REPO_ROOT / "work" / "modular-staging" / "addon-packs" / "nangongwan3d" / "wide-spells"
    for d in (base_stage, addon_stage):
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True, exist_ok=True)

    (base_stage / "pet.json").write_text(json.dumps(base_pet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (base_stage / "voice.json").write_text(json.dumps(base_voice, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for fname in sorted(base_files):
        shutil.copy2(source_dir / fname, base_stage / fname)

    (addon_stage / "addon.json").write_text(json.dumps(addon_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for fname in sorted(addon_files):
        shutil.copy2(source_dir / fname, addon_stage / fname)

    base_zip = REPO_ROOT / "artifacts" / "hd-packs" / "nangongwan3d-hd-v1.0.0.zip"
    addon_zip = REPO_ROOT / "artifacts" / "addon-packs" / "nangongwan3d-wide-spells-v1.0.0.zip"
    base_sha, base_size = _zip_dir(base_stage, "nangongwan3d", base_zip)
    addon_sha, addon_size = _zip_dir(addon_stage, "wide-spells", addon_zip)

    base_meta = {
        "pet_id": "nangongwan3d",
        "display_name": base_pet["displayName"],
        "version": "1.0.0",
        "fps": 24,
        "resolution": "592×764 (2× HiDPI)",
        "pixel_ratio": float(base_pet.get("pixelRatio", 2.0)),
        "description": f"4K 满帧 24 FPS 基础高清包（三形态 {len(base_pet['actions'])} 个核心动作 + 49 条正片纯原声配音；横幅大招后续版本独立扩展）",
        "filename": base_zip.name,
        "sha256": base_sha,
        "size_bytes": base_size,
    }
    (base_zip.parent / "nangongwan3d-hd.meta.json").write_text(
        json.dumps(base_meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    addon_meta = {
        "pet_id": "nangongwan3d",
        "addon_id": "wide-spells",
        "display_name": addon_manifest["displayName"],
        "category": "wide-spells",
        "version": "1.0.0",
        "description": addon_manifest["description"],
        "action_count": len(wide_action_keys),
        "resolution": "1680×945 (16:9 24 FPS)",
        "filename": addon_zip.name,
        "sha256": addon_sha,
        "size_bytes": addon_size,
    }
    (addon_zip.parent / "nangongwan3d-wide-spells.meta.json").write_text(
        json.dumps(addon_meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # Strict validation: Schema + Base-only PetRegistry + Base+Addon PetRegistry & decode
    schema = json.loads((REPO_ROOT / "schemas" / "pet-pack.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(base_pet)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        hd_dir = tmp_path / "hd-packs"
        addon_dir = tmp_path / "addon-packs"
        with zipfile.ZipFile(base_zip) as zf:
            zf.extractall(hd_dir)
        reg_base = PetRegistry(
            REPO_ROOT / "src" / "shiyi_desktop_pet" / "resources" / "pets",
            tmp_path / "pets",
            hd_root=hd_dir,
            hd_enabled_supplier=lambda: frozenset({"nangongwan3d"}),
            addon_root=addon_dir,
        )
        snap_base = reg_base.refresh()
        assert not snap_base.issues, f"Base HD validation issues: {snap_base.issues}"
        ngw_base = snap_base.by_id("nangongwan3d")
        assert ngw_base is not None
        assert len(ngw_base.actions) == len(base_pet["actions"])
        assert ngw_base.installed_addons == ()
        cat_base = AnimationCatalog.load_definition(ngw_base)
        assert cat_base.rendered_frame(cat_base.idle_action_for(cat_base.default_form), 0, "full").body_image.width() > 0

        with zipfile.ZipFile(addon_zip) as zf:
            zf.extractall(addon_dir / "nangongwan3d")
        snap_full = reg_base.refresh()
        assert not snap_full.issues, f"Base+Addon validation issues: {snap_full.issues}"
        ngw_full = snap_full.by_id("nangongwan3d")
        assert ngw_full is not None
        assert len(ngw_full.actions) == len(pet["actions"])
        assert ngw_full.installed_addons == ("wide-spells",)
        assert any(s.key == "reincarnationGrandFinale" for s in ngw_full.sequences)
        cat_full = AnimationCatalog.load_definition(ngw_full)
        moon_img = cat_full.rendered_frame("reincarnationMoon", 0, "full").body_image
        assert (moon_img.width(), moon_img.height()) == (1680, 945), f"Unexpected moon frame size: {moon_img.width()}x{moon_img.height()}"

    return {
        "base": base_meta,
        "addon": addon_meta,
        "base_actions": len(base_pet["actions"]),
        "addon_actions": len(wide_action_keys),
        "total_actions": len(pet["actions"]),
    }


def build_music_pack() -> dict[str, object]:
    src_music = REPO_ROOT / "src" / "shiyi_desktop_pet" / "resources" / "music"
    cat_path = src_music / "music_catalog.json"
    raw_cat = json.loads(cat_path.read_text(encoding="utf-8"))
    raw_cat["displayName"] = "《凡人修仙传》官方原声曲库"
    raw_cat["description"] = "42 首正版 48kHz 原声主题曲与古风配乐（含宋玉大殿抚古筝曲库，按需下载不占安装包体积）"

    stage = REPO_ROOT / "work" / "modular-staging" / "music-packs" / "rmji-ost"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, exist_ok=True)
    (stage / "music_catalog.json").write_text(json.dumps(raw_cat, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    m4a_files = sorted(src_music.glob("*.m4a"))
    assert len(m4a_files) == 42, f"Expected 42 m4a tracks, found {len(m4a_files)}"
    assert not list(src_music.glob("*.ogg")), "Unexpected .ogg files found in official music directory"
    for f in m4a_files:
        shutil.copy2(f, stage / f.name)

    zip_path = REPO_ROOT / "artifacts" / "music-packs" / "rmji-ost-v1.0.0.zip"
    sha, size = _zip_dir(stage, "rmji-ost", zip_path)
    meta = {
        "pack_id": "rmji-ost",
        "display_name": raw_cat["displayName"],
        "version": "1.0.0",
        "description": raw_cat["description"],
        "track_count": len(m4a_files),
        "filename": zip_path.name,
        "sha256": sha,
        "size_bytes": size,
    }
    (zip_path.parent / "rmji-ost.meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(tmp_path)
        tracks = load_installed_music_packs(tmp_path)
        assert len(tracks) == 42, f"Expected 42 loaded tracks, got {len(tracks)}"
        assert all(t.file.suffix.lower() == ".m4a" for t in tracks)

    return meta


def main() -> int:
    ngw_src = REPO_ROOT / "work" / "review-gallery" / "packs" / "nangongwan3d"
    ngw_result = build_nangongwan_modular(ngw_src)
    music_result = build_music_pack()
    print(json.dumps({"nangongwan3d": ngw_result, "music": music_result}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
