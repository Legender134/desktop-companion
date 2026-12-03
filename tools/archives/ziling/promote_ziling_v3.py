from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
GATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "quality-gate-v3"
CANDIDATE = GATE / "candidate-pack" / "ziling_gate_v3"
BUILD_REPORT = GATE / "candidate-review" / "candidate-build-report-v3.json"
RUNTIME_REPORT = GATE / "candidate-review" / "runtime-load-report-v3.json"
REPLAY = ROOT / "work" / "ziling-v3-promotion-replay"
OFFICIAL = REPLAY / "ziling"
ARCHIVE = REPLAY / "ziling-v2-legacy-20260813"
PROMOTION_REPORT = REPLAY / "official-promotion-report-v3.json"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require_validated_candidate() -> tuple[dict[str, object], dict[str, object]]:
    build = json.loads(BUILD_REPORT.read_text(encoding="utf-8"))
    runtime = json.loads(RUNTIME_REPORT.read_text(encoding="utf-8"))
    required_build = {
        "petId": "ziling_gate_v3",
        "actionCount": 27,
        "frameCount": 336,
        "atlasSize": [1536, 8736],
        "allCornersTransparent": True,
        "allLoopsCloseExactly": True,
        "allOrdinaryRequiredEndpointsCloseExactly": True,
    }
    for key, expected in required_build.items():
        if build.get(key) != expected:
            raise ValueError(f"candidate build report failed {key}: {build.get(key)!r}")
    if not all(build.get("stateBoundaryContract", {}).values()):
        raise ValueError("candidate build state boundary contract failed")

    required_runtime = (
        "allAlphaAndVisibleRgbMatchSourcePng",
        "allRequiredFirstLastMatch",
        "allStateBoundariesMatch",
    )
    if runtime.get("registryIssues") or any(not runtime.get(key) for key in required_runtime):
        raise ValueError("candidate runtime report is not fully green")
    if runtime.get("totalFrames") != 336:
        raise ValueError("candidate runtime frame total is not 336")

    atlas = CANDIDATE / "spritesheet.webp"
    if sha256(atlas) != build.get("atlasSha256"):
        raise ValueError("candidate atlas no longer matches the validated build report")
    return build, runtime


def archive_legacy() -> dict[str, object]:
    manifest_path = OFFICIAL / "pet.json"
    atlas_path = OFFICIAL / "spritesheet.webp"
    current = json.loads(manifest_path.read_text(encoding="utf-8"))
    current_version = current.get("spriteVersionNumber")
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    archive_manifest = ARCHIVE / "pet.json"
    archive_atlas = ARCHIVE / "spritesheet.webp"
    if current_version == 2:
        if archive_manifest.exists() or archive_atlas.exists():
            raise ValueError("legacy archive is partial or already exists; refusing to overwrite it")
        shutil.copy2(manifest_path, archive_manifest)
        shutil.copy2(atlas_path, archive_atlas)
    elif current_version == 3:
        if not archive_manifest.is_file() or not archive_atlas.is_file():
            raise ValueError("official v3 exists but the required v2 archive is missing")
    else:
        raise ValueError(f"unexpected existing official Zi Ling sprite version: {current_version!r}")

    archived = json.loads(archive_manifest.read_text(encoding="utf-8"))
    if archived.get("id") != "ziling" or archived.get("spriteVersionNumber") != 2:
        raise ValueError("legacy archive manifest is not Zi Ling v2")
    record = {
        "manifestSha256": sha256(archive_manifest),
        "atlasSha256": sha256(archive_atlas),
        "atlasBytes": archive_atlas.stat().st_size,
    }
    (ARCHIVE / "archive-report.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return record


def formal_manifest() -> dict[str, object]:
    manifest = json.loads((CANDIDATE / "pet.json").read_text(encoding="utf-8"))
    if manifest.get("id") != "ziling_gate_v3":
        raise ValueError("candidate manifest id is unexpected")
    manifest["id"] = "ziling"
    manifest["displayName"] = "紫灵"
    manifest["description"] = (
        "《凡人修仙传》动画紫灵桌面灵伴，按第79话紫纱常态、第136话白衣静候与"
        "第146话灯影辞别造型重绘，含六十四向鼠标注视、双向御风与遁光、日常动作，"
        "以及两套可持续切换的小状态。"
    )
    return manifest


def promote() -> dict[str, object]:
    build, runtime = require_validated_candidate()
    archive_record = archive_legacy()
    manifest = formal_manifest()
    OFFICIAL.mkdir(parents=True, exist_ok=True)

    atlas_tmp = OFFICIAL / "spritesheet.webp.tmp"
    manifest_tmp = OFFICIAL / "pet.json.tmp"
    shutil.copyfile(CANDIDATE / "spritesheet.webp", atlas_tmp)
    manifest_tmp.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(atlas_tmp, OFFICIAL / "spritesheet.webp")
    os.replace(manifest_tmp, OFFICIAL / "pet.json")

    official_atlas = OFFICIAL / "spritesheet.webp"
    if sha256(official_atlas) != build["atlasSha256"]:
        raise ValueError("promoted atlas differs from the validated candidate")
    official_manifest = json.loads((OFFICIAL / "pet.json").read_text(encoding="utf-8"))
    if official_manifest != manifest:
        raise ValueError("promoted manifest differs from the intended formal manifest")

    report = {
        "petId": official_manifest["id"],
        "spriteVersionNumber": official_manifest["spriteVersionNumber"],
        "actionCount": len(official_manifest["actions"]),
        "stateCount": len(official_manifest["states"]),
        "frameCount": build["frameCount"],
        "atlasSize": build["atlasSize"],
        "atlasBytes": official_atlas.stat().st_size,
        "atlasSha256": sha256(official_atlas),
        "sameAtlasAsValidatedCandidate": sha256(official_atlas) == build["atlasSha256"],
        "runtimeCandidatePixelMatch": runtime["allAlphaAndVisibleRgbMatchSourcePng"],
        "legacyArchive": archive_record,
    }
    PROMOTION_REPORT.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return report


if __name__ == "__main__":
    print(json.dumps(promote(), ensure_ascii=False, indent=2))
