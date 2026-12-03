from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtGui import QImage

from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.pet_registry import PetRegistry


ROOT = Path(__file__).resolve().parents[3]
GATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "quality-gate-v3"
WHITE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "white-state-v3"
LANTERN = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "lantern-state-v3"
PACK_ROOT = GATE / "candidate-pack"
EMPTY_BUNDLED_ROOT = GATE / "candidate-empty-bundled"
REPORT = GATE / "candidate-review" / "runtime-load-report-v3.json"


def visible_pixel_differences(source: QImage, decoded: QImage) -> dict[str, int]:
    source = source.convertToFormat(QImage.Format.Format_RGBA8888)
    decoded = decoded.convertToFormat(QImage.Format.Format_RGBA8888)
    if source.size() != decoded.size():
        raise ValueError(f"image size mismatch: {source.size()} != {decoded.size()}")

    alpha = 0
    visible_rgb = 0
    hidden_rgb = 0
    maximum_rgb_delta = 0
    for y in range(source.height()):
        for x in range(source.width()):
            left = source.pixelColor(x, y)
            right = decoded.pixelColor(x, y)
            if left.alpha() != right.alpha():
                alpha += 1
            delta = max(
                abs(left.red() - right.red()),
                abs(left.green() - right.green()),
                abs(left.blue() - right.blue()),
            )
            maximum_rgb_delta = max(maximum_rgb_delta, delta)
            if delta:
                if left.alpha() or right.alpha():
                    visible_rgb += 1
                else:
                    hidden_rgb += 1
    return {
        "alphaPixelDifferences": alpha,
        "visibleRgbPixelDifferences": visible_rgb,
        "transparentHiddenRgbDifferences": hidden_rgb,
        "maximumRgbDelta": maximum_rgb_delta,
    }


def main() -> None:
    EMPTY_BUNDLED_ROOT.mkdir(parents=True, exist_ok=True)
    registry = PetRegistry(
        EMPTY_BUNDLED_ROOT,
        PACK_ROOT,
        validator=AnimationCatalog.load_definition,
    )
    snapshot = registry.refresh()
    issues = [
        {"directory": str(issue.pet_directory), "message": issue.message}
        for issue in snapshot.issues
    ]
    if issues:
        raise ValueError(f"candidate registry issues: {issues}")

    definition = snapshot.by_id("ziling_gate_v3")
    if definition is None:
        raise ValueError("ziling_gate_v3 was not discovered")
    catalog = AnimationCatalog.load_definition(definition)
    manifest = json.loads(definition.manifest_path.read_text(encoding="utf-8"))

    actions: dict[str, object] = {}
    total_frames = 0
    all_visible_pixels_match = True
    all_frame_sequences_first_last_match = True
    all_required_first_last_match = True
    hidden_rgb_difference_total = 0
    for action, entry in manifest["actions"].items():
        decoded_frames = catalog.frames(action)
        if action.startswith("whiteSeated"):
            source_root = WHITE
        elif action.startswith("lanternFarewell"):
            source_root = LANTERN
        else:
            source_root = GATE
        source_paths = sorted((source_root / "runtime-frames" / action).glob("*.png"))
        expected = int(entry["frameCount"])
        if len(decoded_frames) != len(source_paths) or len(decoded_frames) != expected:
            raise ValueError(
                f"{action}: decoded/source/manifest frame counts do not match"
            )

        frame_records = []
        for index, (asset, source_path) in enumerate(zip(decoded_frames, source_paths)):
            source = QImage(str(source_path))
            differences = visible_pixel_differences(source, asset.image)
            visible_match = (
                differences["alphaPixelDifferences"] == 0
                and differences["visibleRgbPixelDifferences"] == 0
            )
            all_visible_pixels_match &= visible_match
            hidden_rgb_difference_total += differences[
                "transparentHiddenRgbDifferences"
            ]
            frame_records.append(
                {
                    "frame": index,
                    "source": str(source_path.relative_to(ROOT)),
                    "atlasCell": [asset.row, asset.column],
                    "alphaAndVisibleRgbMatch": visible_match,
                    **differences,
                }
            )

        first_last_match = (
            decoded_frames[0].image == decoded_frames[-1].image
        )
        all_frame_sequences_first_last_match &= first_last_match
        requires_closed_endpoint = (
            entry.get("role") != "gaze"
            and action not in {
                "whiteSeatedEnter", "whiteSeatedExit",
                "lanternFarewellEnter", "lanternFarewellExit",
            }
        )
        if requires_closed_endpoint:
            all_required_first_last_match &= first_last_match
        spec = catalog.spec(action)
        actions[action] = {
            "frameCount": len(decoded_frames),
            "cycleMs": spec.cycle_ms,
            "firstLastMatch": first_last_match,
            "requiresClosedEndpoint": requires_closed_endpoint,
            "frames": frame_records,
        }
        total_frames += len(decoded_frames)

    purple_boundary = catalog.frames("idle")[0].image
    state_boundary_contract: dict[str, dict[str, bool]] = {}
    for state_key, state in manifest["states"].items():
        state_residents = [choice["action"] for choice in state["residentActions"]]
        enter_frames = catalog.frames(state["enterAction"])
        exit_frames = catalog.frames(state["exitAction"])
        state_boundary = enter_frames[-1].image
        state_boundary_contract[state_key] = {
            "enterStartsOnPurpleIdle": enter_frames[0].image == purple_boundary,
            "enterEndsOnResidentBoundary": all(
                catalog.frames(action)[0].image == state_boundary
                for action in state_residents
            ),
            "allResidentsCloseOnStateBoundary": all(
                catalog.frames(action)[0].image == state_boundary
                and catalog.frames(action)[-1].image == state_boundary
                for action in state_residents
            ),
            "exitStartsOnStateBoundary": exit_frames[0].image == state_boundary,
            "exitEndsOnPurpleIdle": exit_frames[-1].image == purple_boundary,
        }
    all_state_boundaries_match = all(
        value
        for contract in state_boundary_contract.values()
        for value in contract.values()
    )

    report = {
        "registryIssues": issues,
        "choices": [list(choice) for choice in snapshot.choices],
        "petId": catalog.pet_id,
        "spriteVersion": catalog.sprite_version,
        "atlasSize": list(catalog.atlas_size),
        "actionIds": list(catalog.action_ids),
        "menuItems": [list(item) for item in catalog.action_menu_items()],
        "supportsGaze": catalog.supports_gaze,
        "totalFrames": total_frames,
        "allAlphaAndVisibleRgbMatchSourcePng": all_visible_pixels_match,
        "allFrameSequencesFirstLastMatch": all_frame_sequences_first_last_match,
        "allRequiredFirstLastMatch": all_required_first_last_match,
        "stateBoundaryContract": state_boundary_contract,
        "allStateBoundariesMatch": all_state_boundaries_match,
        "transparentHiddenRgbDifferenceTotal": hidden_rgb_difference_total,
        "transparentHiddenRgbNote": (
            "Differences where alpha is zero are invisible and are allowed because "
            "lossless WebP may normalize RGB stored behind fully transparent pixels."
        ),
        "actions": actions,
    }
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if (
        not all_visible_pixels_match
        or not all_required_first_last_match
        or not all_state_boundaries_match
    ):
        raise ValueError("candidate runtime pixel or loop validation failed")
    print(
        json.dumps(
            {
                "petId": catalog.pet_id,
                "actionCount": len(actions),
                "totalFrames": total_frames,
                "registryIssues": len(issues),
                "allAlphaAndVisibleRgbMatchSourcePng": all_visible_pixels_match,
                "allRequiredFirstLastMatch": all_required_first_last_match,
                "allStateBoundariesMatch": all_state_boundaries_match,
                "transparentHiddenRgbDifferenceTotal": hidden_rgb_difference_total,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
