"""Build standard pet-store archives, previews, and catalog metadata."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory
import tomllib
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication, QImage


ROOT = Path(__file__).resolve().parents[1]
if __package__ in ("", None):
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from shiyi_desktop_pet._pet_pack_files import _declared_pack_files, is_valid_pet_id
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.hd_pack_service import _safe_extract_pet_zip
from shiyi_desktop_pet.models import PetDefinition
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.product import resolve_server_url
from shiyi_desktop_pet.ui.previews import _ink_bounds, dominant_color
from shiyi_desktop_pet.ui.state import capabilities
from tools.publish_release import ReleasePublisher


PACKAGE = ROOT / "src/shiyi_desktop_pet"
SOURCE_PETS = PACKAGE / "resources/pets"
OUTPUT = ROOT / "artifacts/pet-store"
DEFAULT_PETS = ("nangongwan", "songyu", "ziling")
SORT_ORDER = {
    **{pet_id: order for order, pet_id in enumerate(DEFAULT_PETS, start=1)},
    "nangongwan3d": len(DEFAULT_PETS) + 1,
}
VERSION = "1.0.0"
_VARIANT_DEFAULTS = {
    "standard": {"label": "轻享", "fps": 11, "pixel_ratio": 1.0, "description": "低帧率 · 轻量分辨率 · 省空间流畅随行"},
    "hd": {"label": "原画", "fps": 24, "pixel_ratio": 1.5, "description": "24 FPS · 动漫原片高精 · 日常主力画质"},
    "uhd": {"label": "母带", "fps": 60, "pixel_ratio": 3.0, "description": "60 FPS · 4K 母带超分 · 支持 300% 缩放不糊"},
}
_STANDARD_ZIP_NAME = re.compile(
    r"(?P<pet_id>[A-Za-z0-9][A-Za-z0-9_-]{0,63}?)-standard"
    r"(?:-v(?P<version>[A-Za-z0-9][A-Za-z0-9._-]{0,39}))?\.zip"
)
_STORE_ZIP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,123}\.zip")


def _pack_files(definition: PetDefinition, excludes: list[str]) -> list[Path]:
    # The whole-pack exclusions only apply to the app's bundled resources.
    archive_excludes = [
        pattern for pattern in excludes
        if pattern != f"resources/pets/{definition.pet_id}/*"
    ]
    return [
        path for path in _declared_pack_files(definition)
        if not any(path.relative_to(PACKAGE).match(pattern) for pattern in archive_excludes)
    ]


def _write_pack(path: Path, pet_id: str, files: Iterable[Path]) -> None:
    with ZipFile(path, "w") as archive:
        for source in files:
            info = ZipInfo(f"{pet_id}/{source.name}")
            info.compress_type = ZIP_STORED if source.suffix == ".webp" else ZIP_DEFLATED
            with source.open("rb") as stream, archive.open(info, "w") as member:
                shutil.copyfileobj(stream, member)


def _validate_pack(path: Path, pet_id: str, extract_dir: Path) -> tuple[PetDefinition, AnimationCatalog]:
    extract_dir.mkdir()
    _safe_extract_pet_zip(path, extract_dir, pet_id, is_bundled=False, pack_name="标准宠物资源包")
    registry = PetRegistry(extract_dir, None, validator=AnimationCatalog.load_definition)
    snapshot, catalog = registry.refresh_with_selected((pet_id,))
    definition = snapshot.by_id(pet_id)
    if definition is None or not isinstance(catalog, AnimationCatalog) or snapshot.issues:
        raise ValueError(f"{path.name} failed runtime validation: {snapshot.issues}")
    catalog.validate_atlases()
    return definition, catalog


def _write_preview(catalog: AnimationCatalog, path: Path) -> str:
    icon = catalog.icon_image().convertToFormat(QImage.Format.Format_RGBA8888)
    preview = icon.copy(_ink_bounds(icon))
    if preview.height() > 384:
        preview = preview.scaledToHeight(384, Qt.TransformationMode.SmoothTransformation)
    if preview.isNull() or not preview.save(str(path), "WEBP", 92):
        raise ValueError(f"Cannot encode the preview for {catalog.pet_id}")
    return dominant_color(preview)


def _metadata(path: Path) -> dict[str, str | int]:
    with path.open("rb") as stream:
        return {
            "sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
            "size_bytes": os.fstat(stream.fileno()).st_size,
        }


def _standard_sources(
    directory: Path, pet_ids: list[str] | tuple[str, ...] | None,
) -> dict[str, tuple[Path, dict]]:
    """Find standard ZIPs and validated-pipeline output directories by pet ID."""
    sources: dict[str, tuple[Path, dict]] = {}
    candidates: dict[str, list[tuple[Path, dict]]] = {}

    def selected(pet_id: str) -> bool:
        return pet_ids is None or pet_id in pet_ids

    def add_metadata(pet_id: str, meta: dict, meta_path: Path) -> None:
        if meta.get("pet_id", pet_id) != pet_id or meta.get("tier", "standard") != "standard":
            raise ValueError(f"Unexpected pet ID or tier in {meta_path}")
        if not selected(pet_id):
            return
        filename = meta.get("filename")
        if not isinstance(filename, str) or not _STORE_ZIP_NAME.fullmatch(filename) or ".." in filename:
            raise ValueError(f"Invalid standard archive filename in {meta_path}")
        sources[pet_id] = (directory / filename, meta)

    index_path = directory / "standard_tiers.meta.json"
    if index_path.is_file():
        index = json.loads(index_path.read_text(encoding="utf-8"))
        if not isinstance(index, dict) or not isinstance(index.get("packs"), list):
            raise ValueError(f"Expected a standard pack list in {index_path}")
        for meta in index["packs"]:
            if not isinstance(meta, dict) or not is_valid_pet_id(meta.get("pet_id")):
                raise ValueError(f"Invalid standard pack entry in {index_path}")
            pet_id = meta["pet_id"]
            if pet_id in sources:
                raise ValueError(f"Duplicate standard pack for {pet_id} in {index_path}")
            add_metadata(pet_id, meta, index_path)

    suffix = "-standard.meta.json"
    for meta_path in sorted(directory.glob(f"*{suffix}")):
        pet_id = meta_path.name.removesuffix(suffix)
        if is_valid_pet_id(pet_id) and selected(pet_id):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                raise ValueError(f"Expected a standard pack object in {meta_path}")
            add_metadata(pet_id, meta, meta_path)

    for path in sorted(directory.iterdir()):
        archive = _STANDARD_ZIP_NAME.fullmatch(path.name) if path.is_file() else None
        if archive is not None:
            pet_id = archive["pet_id"]
            if selected(pet_id) and pet_id not in sources:
                if ".." in path.name:
                    raise ValueError(f"Invalid standard archive filename: {path.name}")
                candidates.setdefault(pet_id, []).append((path, {"version": archive["version"]}))
        elif is_valid_pet_id(path.name) and selected(path.name) and (path / "pet.json").is_file():
            candidates.setdefault(path.name, [])

    for pet_id, archives in candidates.items():
        if pet_id in sources:
            continue
        if len(archives) > 1:
            raise ValueError(f"Multiple standard archives for {pet_id}; select one with {pet_id}{suffix}")
        sources[pet_id] = archives[0] if archives else (directory / pet_id, {})
    return sources


def _variant_metadata(
    archive: Path, tier: str, definition: PetDefinition, catalog: AnimationCatalog, meta: dict,
) -> dict:
    idle = catalog.definition(catalog.idle_action).spec
    defaults = _VARIANT_DEFAULTS[tier]
    width, height = catalog.base_body_size(catalog.default_form)
    fps = max(1, round(1000 * idle.frame_count / idle.cycle_ms))
    return {
        "filename": archive.name,
        "label": str(meta.get("label") or defaults["label"]),
        "version": str(meta.get("version") or VERSION),
        "fps": fps if tier == "standard" else int(meta.get("fps") or fps),
        "resolution": str(meta.get("resolution") or f"{width}×{height}"),
        "pixel_ratio": (
            definition.pixel_ratio if tier == "standard"
            else float(meta.get("pixel_ratio") or definition.pixel_ratio)
        ),
        "description": str(meta.get("description") or defaults["description"]),
        **_metadata(archive),
    }


def _load_packaged_variant(
    pet_id: str, tier: str, artifacts_dir: Path, work: Path,
) -> tuple[dict, Path] | None:
    meta_path = artifacts_dir / f"{pet_id}-{tier}.meta.json"
    if not meta_path.is_file():
        return None
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    archive_name = str(meta.get("filename", "")).strip()
    if not archive_name:
        raise ValueError(f"Missing filename in {meta_path}")
    source_zip = artifacts_dir / archive_name
    if not source_zip.is_file():
        raise FileNotFoundError(f"Missing {tier} archive referenced by {meta_path}: {source_zip}")
    staged_zip = work / archive_name
    shutil.copy2(source_zip, staged_zip)
    definition, catalog = _validate_pack(staged_zip, pet_id, work / f"extract-{pet_id}-{tier}")
    return _variant_metadata(staged_zip, tier, definition, catalog, meta), staged_zip


def build_catalog(
    pet_ids: list[str] | tuple[str, ...] | None = None,
    output: Path = OUTPUT,
    *,
    standard_artifacts: Path | None = None,
    hd_artifacts: Path | None = None,
    uhd_artifacts: Path | None = None,
) -> dict:
    standard_sources = (
        _standard_sources(Path(standard_artifacts), pet_ids)
        if standard_artifacts is not None else {}
    )
    if pet_ids is None:
        pet_ids = (*DEFAULT_PETS, *sorted(standard_sources))
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    _app = QGuiApplication.instance() or QGuiApplication([])
    with (ROOT / "pyproject.toml").open("rb") as project_file:
        excludes = tomllib.load(project_file)["tool"]["setuptools"]["exclude-package-data"][
            "shiyi_desktop_pet"
        ]
    output.mkdir(parents=True, exist_ok=True)
    (output / "previews").mkdir(exist_ok=True)
    entries = []
    with TemporaryDirectory(prefix=".build-", dir=output) as temp:
        work = Path(temp)
        for pet_id in dict.fromkeys(pet_ids):
            if not is_valid_pet_id(pet_id):
                raise ValueError(f"Invalid pet ID: {pet_id}")
            archive = work / f"{pet_id}-standard-v{VERSION}.zip"
            imported = standard_sources.get(pet_id)
            source_path, meta = imported or (SOURCE_PETS / pet_id, {})
            if imported and source_path.suffix == ".zip":
                archive = work / source_path.name
                shutil.copy2(source_path, archive)
            else:
                source = PetRegistry._load_definition(source_path, is_bundled=False)
                files = _declared_pack_files(source) if imported else _pack_files(source, excludes)
                _write_pack(archive, pet_id, files)
            definition, catalog = _validate_pack(archive, pet_id, work / f"extract-{pet_id}")

            standard = _variant_metadata(archive, "standard", definition, catalog, meta)
            for field in ("sha256", "size_bytes"):
                if field in meta and meta[field] != standard[field]:
                    raise ValueError(f"{source_path} does not match its standard pack {field} metadata")
            preview = work / f"{pet_id}.webp"
            accent = _write_preview(catalog, preview)
            preview_info = _metadata(preview)
            variants: dict[str, dict] = {"standard": standard}
            for tier, art_dir in (("hd", hd_artifacts), ("uhd", uhd_artifacts)):
                if art_dir is not None:
                    loaded = _load_packaged_variant(pet_id, tier, Path(art_dir), work)
                    if loaded is not None:
                        variants[tier] = loaded[0]
            entries.append({
                "pet_id": pet_id,
                "display_name": definition.display_name,
                "description": definition.description,
                "tags": list(capabilities(definition)),
                "accent_color": accent,
                "sort_order": SORT_ORDER.get(pet_id, 100),
                "preview_filename": preview.name,
                "preview_sha256": preview_info["sha256"],
                "preview_size_bytes": preview_info["size_bytes"],
                "variants": variants,
            })

        archive_names = [
            variant["filename"].casefold()
            for entry in entries for variant in entry["variants"].values()
        ]
        if len(archive_names) != len(set(archive_names)):
            raise ValueError("Catalog variants must have distinct archive filenames")
        result = {"pets": entries}
        catalog_path = work / "catalog.json"
        catalog_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for entry in entries:
            for variant in entry["variants"].values():
                filename = variant["filename"]
                (work / filename).replace(output / filename)
            filename = entry["preview_filename"]
            (work / filename).replace(output / "previews" / filename)
        catalog_path.replace(output / catalog_path.name)
    return result


def _publish(catalog: dict, output: Path, server: str, password: str) -> None:
    publisher = ReleasePublisher(server)
    publisher.post("/admin/login", {"password": password})
    endpoint = "/admin/api/pet-store"
    for pet in catalog["pets"]:
        preview_name = pet["preview_filename"]
        publisher.upload(
            f"{endpoint}/preview/{preview_name}", output / "previews" / preview_name,
            pet["preview_sha256"], pet["preview_size_bytes"],
        )
        upsert_variants = {}
        for tier, variant in pet["variants"].items():
            archive_name = variant["filename"]
            publisher.upload(
                f"{endpoint}/upload/{archive_name}", output / archive_name,
                variant["sha256"], variant["size_bytes"],
            )
            upsert_variants[tier] = {
                **{key: variant[key] for key in ("label", "version", "fps", "resolution", "pixel_ratio", "description")},
                "filename": archive_name,
            }
        publisher.post(f"{endpoint}/upsert", {
            **{key: pet[key] for key in ("pet_id", "display_name", "description", "tags", "accent_color", "sort_order")},
            "preview_filename": preview_name,
            "variants": upsert_variants,
        })


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pets", nargs="+", metavar="PET_ID",
        help="Select pet IDs (default: built-ins and imported standard packs)",
    )
    parser.add_argument("--output", type=Path, default=OUTPUT, help="Output directory for generated packs")
    parser.add_argument("--standard-dir", type=Path, help="Directory with prebuilt standard ZIPs or pet pack directories")
    parser.add_argument("--hd-dir", type=Path, default=None, help="Directory with packaged HD .zip + .meta.json files")
    parser.add_argument("--uhd-dir", type=Path, default=None, help="Directory with packaged UHD .zip + .meta.json files")
    parser.add_argument("--include-hd", action="store_true", help="Include artifacts/hd-packs when --hd-dir is omitted")
    parser.add_argument("--include-uhd", action="store_true", help="Include artifacts/uhd-packs when --uhd-dir is omitted")
    parser.add_argument("--upload", action="store_true", help="Publish through the server admin API")
    parser.add_argument("--server", default=os.environ.get("COMPANION_ADMIN_URL"),
                        help="Use COMPANION_ADMIN_URL or the configured HTTPS server")
    parser.add_argument("--password", help="Defaults to COMPANION_ADMIN_PASSWORD")
    args = parser.parse_args(argv)
    output = args.output.resolve()
    hd_dir = args.hd_dir.resolve() if args.hd_dir is not None else (ROOT / "artifacts/hd-packs" if args.include_hd else None)
    uhd_dir = args.uhd_dir.resolve() if args.uhd_dir is not None else (ROOT / "artifacts/uhd-packs" if args.include_uhd else None)
    password = args.password or os.environ.get("COMPANION_ADMIN_PASSWORD", "")
    if args.upload and not password:
        parser.error("--upload requires --password or COMPANION_ADMIN_PASSWORD")
    try:
        catalog = build_catalog(
            args.pets, output=output, standard_artifacts=args.standard_dir,
            hd_artifacts=hd_dir, uhd_artifacts=uhd_dir,
        )
        if args.upload:
            _publish(catalog, output, resolve_server_url(args.server), password)
    except (BadZipFile, OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"Pet store build failed: {error}\n")
    print(f"Built {len(catalog['pets'])} pet store packs in {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
