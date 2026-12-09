"""Derive lightweight 轻享 (standard: ~12 FPS, 1.0× logical resolution) pet packs directly
from verified 原画 (HD 24 FPS) archives, preserving all v3.7+ actions, voices, audio, and timing.
Also updates displayName/description in nangongwan3d HD archive -> '南宫婉'.
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import math
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import zipfile

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from PySide6.QtGui import QGuiApplication

from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.hd_pack_service import _safe_extract_pet_zip
from shiyi_desktop_pet.pet_registry import PetRegistry


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _validate_zip(zip_path: Path, pet_id: str) -> tuple[int, int, int, int]:
    """Extract into temp dir and validate via PetRegistry + AnimationCatalog.validate_atlases()."""
    with TemporaryDirectory(prefix=f".val-{pet_id}-") as tmp:
        dest = Path(tmp)
        _safe_extract_pet_zip(zip_path, dest, pet_id, is_bundled=False, pack_name="轻享宠物资源包")
        reg = PetRegistry(dest, None, validator=AnimationCatalog.load_definition)
        snap, catalog = reg.refresh_with_selected((pet_id,))
        defn = snap.by_id(pet_id)
        if defn is None or not isinstance(catalog, AnimationCatalog) or snap.issues:
            raise RuntimeError(f"Validation failed for {zip_path.name}: {snap.issues}")
        catalog.validate_atlases()
        idle = catalog.spec(catalog.idle_action)
        fps = max(1, round(1000 * idle.frame_count / idle.cycle_ms))
        w, h = catalog.base_body_size(catalog.default_form)
        return len(defn.actions), fps, w, h


def patch_nangongwan3d_hd_name() -> dict:
    """Update nangongwan3d HD zip pet.json displayName -> '南宫婉' and rewrite meta.json."""
    hd_dir = REPO_ROOT / "artifacts/hd-packs"
    zip_path = hd_dir / "nangongwan3d-hd-v1.0.0.zip"
    meta_path = hd_dir / "nangongwan3d-hd.meta.json"
    new_desc = (
        "《凡人修仙传》动漫正片南宫婉三形态音画同步桌宠（蓝银常服 / 朱雀环御宝 / 落云宗常服三形态 "
        "48 个核心动作、1:1 自然御风与干脆起落、纯光球双向遁光与 49 条官方动漫原声配音）。"
    )
    with TemporaryDirectory(prefix=".patch-ngw-", dir=hd_dir) as tmp:
        out_zip = Path(tmp) / zip_path.with_suffix(".zip.tmp").name
        with zipfile.ZipFile(zip_path, "r") as zin, zipfile.ZipFile(out_zip, "w") as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename == "nangongwan3d/pet.json":
                    manifest = json.loads(data.decode("utf-8"))
                    manifest["displayName"] = "南宫婉"
                    manifest["description"] = new_desc
                    data = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                new_info = zipfile.ZipInfo(info.filename)
                new_info.compress_type = info.compress_type
                zout.writestr(new_info, data)
        n_acts, fps, w, h = _validate_zip(out_zip, "nangongwan3d")
        sha = _sha256(out_zip)
        sz = out_zip.stat().st_size
        os.replace(out_zip, zip_path)

    meta = {
        "pet_id": "nangongwan3d",
        "tier": "hd",
        "display_name": "南宫婉",
        "version": "1.0.0",
        "fps": fps,
        "resolution": "576×744 (1.5× 原画)",
        "pixel_ratio": 1.5,
        "description": "24 FPS 动漫原画包（南宫婉蓝银 / 朱雀环 / 落云宗 3 形态 48 个核心动作、纯光球遁光与 49 条官方动漫原声配音）",
        "filename": zip_path.name,
        "sha256": sha,
        "size_bytes": sz,
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[PATCHED HD] nangongwan3d -> '南宫婉': {n_acts} actions, {fps}fps, {sz/1048576:.2f} MiB, sha={sha[:12]}")
    return meta


def _load_atlas_cells(zf: zipfile.ZipFile, prefix: str, atlas_def: dict) -> dict[tuple[int, int], Image.Image]:
    """Decode all row strips or full atlas image lazily per row."""
    cw = int(atlas_def["cellWidth"])
    ch = int(atlas_def["cellHeight"])
    cells: dict[tuple[int, int], Image.Image] = {}
    row_strips = atlas_def.get("rowStrips")
    if row_strips:
        for r, strip_name in enumerate(row_strips):
            with Image.open(io.BytesIO(zf.read(f"{prefix}/{strip_name}"))) as im:
                rgba = im.convert("RGBA")
                cols = rgba.width // cw
                for c in range(cols):
                    cells[(r, c)] = rgba.crop((c * cw, 0, (c + 1) * cw, ch))
    else:
        with Image.open(io.BytesIO(zf.read(f"{prefix}/{atlas_def['path']}"))) as im:
            rgba = im.convert("RGBA")
            cols = rgba.width // cw
            rows = rgba.height // ch
            for r in range(rows):
                for c in range(cols):
                    cells[(r, c)] = rgba.crop((c * cw, r * ch, (c + 1) * cw, (r + 1) * ch))
    return cells


def _pack_cells_to_atlases(
    unique_frames: list[Image.Image],
    cell_w: int,
    cell_h: int,
    out_dir: Path,
    *,
    cols_per_row: int = 16,
    max_rows_per_atlas: int = 20,
    webp_quality: int = 80,
) -> tuple[dict[str, dict], list[tuple[str, int, int]]]:
    """Pack resized RGBA frames into compact 1× WebP atlases and return (atlases_dict, frame_locations)."""
    frames_per_atlas = cols_per_row * max_rows_per_atlas
    atlases: dict[str, dict] = {}
    locations: list[tuple[str, int, int]] = []
    total = len(unique_frames)
    num_atlases = max(1, math.ceil(total / frames_per_atlas))
    idx = 0
    for a_i in range(num_atlases):
        batch = unique_frames[idx : idx + frames_per_atlas]
        idx += len(batch)
        rows = max(1, math.ceil(len(batch) / cols_per_row))
        cols = min(cols_per_row, len(batch)) if rows == 1 else cols_per_row
        sheet = Image.new("RGBA", (cols * cell_w, rows * cell_h), (0, 0, 0, 0))
        atlas_key = "main" if a_i == 0 else f"main_{a_i + 1}"
        filename = "spritesheet.webp" if a_i == 0 else f"spritesheet_{a_i + 1}.webp"
        for k, frame in enumerate(batch):
            r, c = divmod(k, cols)
            sheet.paste(frame, (c * cell_w, r * cell_h))
            locations.append((atlas_key, r, c))
        sheet.save(out_dir / filename, format="WEBP", quality=webp_quality, method=4)
        atlases[atlas_key] = {
            "path": filename,
            "cellWidth": cell_w,
            "cellHeight": cell_h,
        }
    return atlases, locations


def build_standard_from_hd(
    pet_id: str,
    hd_zip: Path,
    out_zip: Path,
    *,
    version: str,
    display_name: str,
    webp_quality: int = 80,
) -> dict:
    """Create a 1.0× ~12fps 轻享 standard zip from an existing verified 24fps HD zip."""
    with TemporaryDirectory(prefix=f".std-{pet_id}-") as tmp:
        stage = Path(tmp) / pet_id
        stage.mkdir(parents=True)
        with zipfile.ZipFile(hd_zip, "r") as zf:
            prefix = pet_id
            manifest = json.loads(zf.read(f"{prefix}/pet.json").decode("utf-8"))
            pr = float(manifest.get("pixelRatio", 1.0))
            if pr <= 1.0:
                raise ValueError(f"Expected HiDPI HD archive (pixelRatio>1), got {pr}")

            # Copy all non-atlas, non-manifest assets (audio, voices, music.json) verbatim
            old_atlas_files: set[str] = set()
            for adef in manifest["atlases"].values():
                old_atlas_files.add(adef["path"])
                for s in adef.get("rowStrips") or []:
                    old_atlas_files.add(s)
            for member in zf.namelist():
                if not member.startswith(f"{prefix}/") or member.endswith("/"):
                    continue
                fname = member[len(prefix) + 1 :]
                if fname == "pet.json" or fname in old_atlas_files or fname == ".pack-receipt.json":
                    continue
                (stage / fname).write_bytes(zf.read(member))

            # Decode all source HD atlases once
            atlas_cells: dict[str, dict[tuple[int, int], Image.Image]] = {}
            atlas_dims: dict[str, tuple[int, int]] = {}
            for akey, adef in manifest["atlases"].items():
                atlas_cells[akey] = _load_atlas_cells(zf, prefix, adef)
                atlas_dims[akey] = (int(adef["cellWidth"]), int(adef["cellHeight"]))

            new_manifest = copy.deepcopy(manifest)
            new_manifest["displayName"] = display_name
            new_manifest.pop("pixelRatio", None)
            new_manifest.pop("atlases", None)

            action_kept: dict[str, list[int]] = {}
            for aid, act in manifest["actions"].items():
                fc = int(act["frameCount"])
                durs = act.get("frameDurations")
                fms = act.get("frameMs")
                if durs is None and fms is not None and int(fms) <= 55 and fc >= 24:
                    kept = list(range(0, fc, 2))
                else:
                    kept = list(range(fc))
                action_kept[aid] = kept

            # Bucket atlases cleanly by target 1x cell size (supports wide/dome atlases like songyu's 432x608)
            cols_per_row = 16
            max_rows_per_atlas = 20
            max_per_atlas = cols_per_row * max_rows_per_atlas

            # Share spans that reference the same source cells in the same order.
            span_cache: dict[tuple[str, int, int, tuple[int, ...]], tuple[str, int, int]] = {}
            bucket_atlases: dict[tuple[int, int], list[tuple[str, list[Image.Image]]]] = {}

            def std_dims_for(src_atlas: str) -> tuple[int, int]:
                cw, ch = atlas_dims[src_atlas]
                return max(16, round(cw / pr)), max(16, round(ch / pr))

            def alloc_span(size_key: tuple[int, int], frames: list[Image.Image]) -> tuple[str, int, int]:
                if len(frames) > max_per_atlas:
                    raise ValueError(f"Action frame count {len(frames)} exceeds atlas capacity {max_per_atlas}")
                blist = bucket_atlases.setdefault(size_key, [])
                if not blist or len(blist[-1][1]) + len(frames) > max_per_atlas:
                    total_existing = sum(len(v) for v in bucket_atlases.values())
                    a_key = "main" if total_existing == 0 else f"main{total_existing + 1}"
                    blist.append((a_key, []))
                a_key, bucket = blist[-1]
                start_flat = len(bucket)
                bucket.extend(frames)
                r, c = divmod(start_flat, cols_per_row)
                return a_key, r, c

            def get_source_cell(akey: str, start_row: int, start_col: int, offset: int) -> Image.Image:
                src_cells = atlas_cells[akey]
                max_col = max(c for _, c in src_cells.keys()) + 1
                flat = start_row * max_col + start_col + offset
                r, c = divmod(flat, max_col)
                return src_cells[(r, c)]

            # Reserve iconFrame first at (main, 0, 0)
            ic = manifest.get("iconFrame", {"atlas": next(iter(atlas_dims)), "row": 0, "column": 0})
            ic_size = std_dims_for(ic["atlas"])
            icon_src = atlas_cells[ic["atlas"]][(int(ic["row"]), int(ic["column"]))]
            icon_resized = icon_src.resize(ic_size, Image.Resampling.LANCZOS)
            ic_atlas, ic_r, ic_c = alloc_span(ic_size, [icon_resized])
            new_manifest["iconFrame"] = {"atlas": ic_atlas, "row": ic_r, "column": ic_c}

            # Process every action
            form_fx = new_manifest.get("formTransitionEffect")
            for aid, act in new_manifest["actions"].items():
                kept = action_kept[aid]
                old_fc = int(act["frameCount"])
                new_fc = len(kept)
                act["frameCount"] = new_fc
                if new_fc != old_fc and act.get("frameMs") is not None:
                    old_total = old_fc * int(act["frameMs"])
                    act["frameMs"] = max(16, round(old_total / new_fc))

                def remap_idx(old_idx: int) -> int:
                    best_i = 0
                    for i, k in enumerate(kept):
                        if k <= old_idx:
                            best_i = i
                    return min(best_i, new_fc - 1)

                if "travelStartFrame" in act:
                    act["travelStartFrame"] = remap_idx(int(act["travelStartFrame"]))
                if "travelEndFrame" in act:
                    act["travelEndFrame"] = max(act.get("travelStartFrame", 0), remap_idx(int(act["travelEndFrame"])))
                if form_fx and form_fx.get("action") == aid and "swapFrame" in form_fx:
                    form_fx["swapFrame"] = remap_idx(int(form_fx["swapFrame"]))

                for layer in act["layers"]:
                    src_atlas = layer["atlas"]
                    src_row = int(layer.get("row", 0))
                    src_col = int(layer.get("startColumn", 0))
                    size_key = std_dims_for(src_atlas)
                    frame_map = layer.get("frameMap")
                    if frame_map is None:
                        source_indices = tuple(kept)
                    else:
                        compact_indices: dict[int, int] = {}
                        new_map = []
                        for timeline_index in kept:
                            source_index = frame_map[timeline_index]
                            if source_index is None:
                                new_map.append(None)
                            else:
                                new_map.append(compact_indices.setdefault(source_index, len(compact_indices)))
                        source_indices = tuple(compact_indices)
                        layer["frameMap"] = new_map
                    cache_key = (src_atlas, src_row, src_col, source_indices)
                    if cache_key in span_cache:
                        new_atlas, new_row, new_col = span_cache[cache_key]
                    else:
                        resized_frames = [
                            get_source_cell(src_atlas, src_row, src_col, idx).resize(
                                size_key, Image.Resampling.LANCZOS
                            )
                            for idx in source_indices
                        ]
                        if not resized_frames:
                            # An entirely skipped layer still needs an atlas with its cell dimensions.
                            resized_frames = [Image.new("RGBA", size_key)]
                        new_atlas, new_row, new_col = alloc_span(size_key, resized_frames)
                        span_cache[cache_key] = (new_atlas, new_row, new_col)
                    layer["atlas"] = new_atlas
                    layer["row"] = new_row
                    layer["startColumn"] = new_col
                    if "anchorX" in layer:
                        layer["anchorX"] = round(int(layer["anchorX"]) / pr)
                    if "anchorY" in layer:
                        layer["anchorY"] = round(int(layer["anchorY"]) / pr)
                    if "offsetX" in layer:
                        layer["offsetX"] = round(int(layer["offsetX"]) / pr)
                    if "offsetY" in layer:
                        layer["offsetY"] = round(int(layer["offsetY"]) / pr)

            # Save packed atlases
            atlases_dict: dict[str, dict] = {}
            total_atlases = 0
            for (cw, ch), blist in bucket_atlases.items():
                for akey, frames in blist:
                    total_atlases += 1
                    rows = max(1, math.ceil(len(frames) / cols_per_row))
                    cols = cols_per_row if rows > 1 else max(1, len(frames))
                    sheet = Image.new("RGBA", (cols * cw, rows * ch), (0, 0, 0, 0))
                    for k, im in enumerate(frames):
                        r, c = divmod(k, cols)
                        sheet.paste(im, (c * cw, r * ch))
                    fname = "spritesheet.webp" if akey == "main" else f"spritesheet_{akey}.webp"
                    sheet.save(stage / fname, format="WEBP", quality=webp_quality, method=4)
                    atlases_dict[akey] = {
                        "path": fname,
                        "cellWidth": cw,
                        "cellHeight": ch,
                    }
            new_manifest["atlases"] = atlases_dict
            (stage / "pet.json").write_text(
                json.dumps(new_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )

        # Write distribution ZIP
        out_zip.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".build-", dir=out_zip.parent) as zip_stage:
            tmp_zip = Path(zip_stage) / out_zip.with_suffix(".zip.tmp").name
            with zipfile.ZipFile(tmp_zip, "w") as zout:
                for fp in sorted(stage.iterdir()):
                    if not fp.is_file():
                        continue
                    comp = zipfile.ZIP_STORED if fp.suffix.lower() == ".webp" else zipfile.ZIP_DEFLATED
                    zout.write(fp, f"{pet_id}/{fp.name}", compress_type=comp)
            n_acts, fps, w, h = _validate_zip(tmp_zip, pet_id)
            sha = _sha256(tmp_zip)
            sz = tmp_zip.stat().st_size
            os.replace(tmp_zip, out_zip)
    print(
        f"[BUILT STD 轻享] {pet_id} ({display_name}): {n_acts} actions, {fps}fps, {w}x{h}, "
        f"{total_atlases} atlases, {sz/1048576:.2f} MiB, sha={sha[:12]}"
    )
    return {
        "pet_id": pet_id,
        "tier": "standard",
        "label": "轻享",
        "display_name": display_name,
        "version": version,
        "fps": fps,
        "resolution": f"{w}×{h} (1× 轻享)",
        "pixel_ratio": 1.0,
        "filename": out_zip.name,
        "sha256": sha,
        "size_bytes": sz,
    }


def main() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    _app = QGuiApplication.instance() or QGuiApplication([])

    patch_nangongwan3d_hd_name()

    store_dir = REPO_ROOT / "artifacts/pet-store-latest"
    store_dir.mkdir(parents=True, exist_ok=True)
    hd_dir = REPO_ROOT / "artifacts/hd-packs"

    from tools.build_pet_store_packs import build_catalog

    metas = []
    with TemporaryDirectory(prefix=".standards-", dir=store_dir) as tmp:
        standard_dir = Path(tmp)
        for pet_id, ver, dname in [
            ("songyu", "2.0.0", "宋玉"),
            ("ziling", "2.0.0", "紫灵"),
            ("nangongwan3d", "1.0.0", "南宫婉"),
        ]:
            metas.append(
                build_standard_from_hd(
                    pet_id, hd_dir / f"{pet_id}-hd-v{ver}.zip",
                    standard_dir / f"{pet_id}-standard-v{ver}.zip", version=ver, display_name=dname,
                )
            )
        build_catalog(
            ["nangongwan", *(meta["pet_id"] for meta in metas)],
            output=store_dir,
            standard_artifacts=standard_dir,
        )

    (store_dir / "standard_tiers.meta.json").write_text(
        json.dumps({"packs": metas}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("ALL_STANDARD_AND_HD_PACKS_READY")


if __name__ == "__main__":
    main()
