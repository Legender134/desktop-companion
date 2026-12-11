import json
import os
from pathlib import Path
import re
import shutil
import weakref

import pytest
from PySide6.QtGui import QColor, QImage

from shiyi_desktop_pet import _animation_atlas, pet_registry
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.models import (
    ActionRole,
    PetActionDefinition,
    PetActionLayerDefinition,
    PetAtlasDefinition,
    PetAutoplayDefinition,
    PetCooldownGroupDefinition,
    PetFormDefinition,
    PetSequenceDefinition,
    PetSequenceStep,
    PetTransformationDefinition,
)
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.resource_locator import resource_root


from pack_support import dynamic_atlas, dynamic_manifest, write_fixture_atlases, write_manifest


def _write_pack(root, pet_id, *, manifest_id=None, sprite_version=4,
                spritesheet_path="spritesheet.webp", icon_frame=None):
    manifest = dynamic_manifest(pet_id)
    manifest["id"] = manifest_id or pet_id
    manifest["spriteVersionNumber"] = sprite_version
    manifest["atlases"]["character"]["path"] = spritesheet_path
    if icon_frame is not None:
        manifest["iconFrame"] = icon_frame
    directory = write_manifest(root, manifest, dirname=pet_id)
    write_fixture_atlases(directory, manifest)
    return directory


def _valid_manifest() -> dict[str, object]:
    def layer(
        atlas: str = "character",
        row: int = 0,
        *,
        hit_test: bool = True,
        frame_map: list[int | None] | None = None,
    ) -> dict[str, object]:
        result: dict[str, object] = {
            "atlas": atlas,
            "row": row,
            "startColumn": 0,
            "anchorX": 96,
            "anchorY": 200,
            "hitTest": hit_test,
        }
        if frame_map is not None:
            result["frameMap"] = frame_map
        return result

    def action(
        label: str,
        role: str,
        row: int,
        *,
        direction: str | None = None,
        frame_count: int = 4,
        layers: list[dict[str, object]] | None = None,
        loop: bool = False,
    ) -> dict[str, object]:
        result: dict[str, object] = {
            "label": label,
            "role": role,
            "frameCount": frame_count,
            "frameMs": 100,
            "loop": loop,
            "layers": layers or [layer(row=row)],
        }
        if direction is not None:
            result["direction"] = direction
        return result

    actions = {
        "idle": action("Idle", "idle", 0, loop=True),
        "moveRight": action("Move right", "move", 1, direction="right", loop=True),
        "moveLeft": action("Move left", "move", 2, direction="left", loop=True),
        "gaze": action("Gaze", "gaze", 3, frame_count=16, loop=True),
        "spell": action(
            "Spell",
            "interaction",
            4,
            layers=[
                layer("effects", 0, hit_test=False, frame_map=[0, 1, 2, 3]),
                layer("character", 4, hit_test=True),
            ],
        ),
        "transformEnter": action("Transform", "interaction", 5),
        "whiteFoxIdle": action("Fox idle", "idle", 6, loop=True),
        "whiteFoxMoveRight": action(
            "Fox move right", "move", 7, direction="right", loop=True
        ),
        "whiteFoxMoveLeft": action(
            "Fox move left", "move", 8, direction="left", loop=True
        ),
        "whiteFoxRest": action("Fox rest", "interaction", 9),
        "transformExit": action("Return", "interaction", 10),
    }
    autoplay = {
        "bucket": "commonTransform",
        "weight": 20,
        "minDelayMs": 1000,
        "maxDelayMs": 2000,
        "cooldownGroups": ["global"],
    }
    return {
        "id": "fixtureV4",
        "displayName": "Fixture v4",
        "description": "Valid two-atlas v4 fixture",
        "spriteVersionNumber": 4,
        "defaultForm": "foxEaredHuman",
        "iconFrame": {"atlas": "character", "row": 0, "column": 0},
        "atlases": {
            "character": {"path": "character.webp", "cellWidth": 192, "cellHeight": 208},
            "effects": {"path": "effects.webp", "cellWidth": 384, "cellHeight": 416},
        },
        "cooldownGroups": {"global": {"cooldownMs": 5000}},
        "actions": actions,
        "forms": {
            "foxEaredHuman": {
                "label": "Fox-eared human",
                "idleAction": "idle",
                "moveRightAction": "moveRight",
                "moveLeftAction": "moveLeft",
                "gazeAction": "gaze",
                "representativeAction": "idle",
                "interactionActions": ["spell", "transformEnter"],
            },
            "whiteFox": {
                "label": "White fox",
                "idleAction": "whiteFoxIdle",
                "moveRightAction": "whiteFoxMoveRight",
                "moveLeftAction": "whiteFoxMoveLeft",
                "representativeAction": "whiteFoxIdle",
                "interactionActions": ["whiteFoxRest"],
            },
        },
        "transformations": {
            "becomeWhiteFox": {
                "label": "Become a white fox",
                "fromForm": "foxEaredHuman",
                "toForm": "whiteFox",
                "enterAction": "transformEnter",
                "residentActions": [{"action": "whiteFoxRest", "weight": 100}],
                "exitAction": "transformExit",
                "minDurationMs": 1000,
                "maxDurationMs": 2000,
                "showInMenu": True,
                "autoplay": autoplay,
            }
        },
        "sequences": {
            "spellSequence": {
                "label": "Cast spell",
                "showInMenu": True,
                "steps": [
                    {
                        "action": "spell",
                        "repeatCount": 1,
                        "holdMs": 0,
                        "safeStopAfter": True,
                    }
                ],
            }
        },
    }





def _write_valid_pack(root: Path, pet_id: str) -> Path:
    manifest = _valid_manifest()
    manifest["id"] = pet_id
    manifest["displayName"] = pet_id.title()
    directory = write_manifest(root, manifest)
    write_fixture_atlases(directory, manifest)
    return directory


def _write_and_refresh(
    tmp_path: Path,
    manifest: dict[str, object],
    prepare_directory=None,
):
    root = tmp_path / "pets"
    directory = write_manifest(root, manifest)
    write_fixture_atlases(directory, manifest)
    if prepare_directory is not None:
        prepare_directory(directory)
    return PetRegistry(root, None).refresh()


def test_schema_declares_fixed_limits_and_required_sections():
    schema = json.loads(
        (Path(__file__).parents[1] / "schemas" / "pet-pack.schema.json").read_text(
            encoding="utf-8"
        )
    )
    assert schema["properties"]["spriteVersionNumber"]["const"] == 4
    assert schema["properties"]["actions"]["maxProperties"] == 128
    assert schema["properties"]["forms"]["maxProperties"] == 16
    assert schema["properties"]["transformations"]["maxProperties"] == 32
    assert schema["properties"]["sequences"]["maxProperties"] == 16
    assert set(schema["required"]) >= {
        "id",
        "displayName",
        "spriteVersionNumber",
        "defaultForm",
        "atlases",
        "actions",
        "forms",
    }


def test_schema_closes_id_maps_and_documents_frame_map_runtime_validation():
    schema = json.loads(
        (Path(__file__).parents[1] / "schemas" / "pet-pack.schema.json").read_text(
            encoding="utf-8"
        )
    )
    definitions = schema["$defs"]
    expected_values = {
        "atlases": "atlas",
        "cooldownGroups": "cooldownGroup",
        "actions": "action",
        "forms": "form",
        "transformations": "transformation",
        "sequences": "sequence",
    }

    for name, value_definition in expected_values.items():
        mapping = definitions[name]
        id_pattern = definitions["actionId" if name == "actions" else "id"]["pattern"]
        assert mapping["additionalProperties"] is False
        assert mapping["patternProperties"] == {
            id_pattern: {"$ref": f"#/$defs/{value_definition}"}
        }
        assert re.fullmatch(id_pattern, "validId")
        assert bool(re.fullmatch(id_pattern, "run-right")) == (name == "actions")
        assert not re.fullmatch(id_pattern, "invalid/id")
        assert not re.fullmatch(id_pattern, "9invalid")

    frame_map = definitions["layer"]["properties"]["frameMap"]
    assert frame_map["minItems"] == 1
    assert frame_map["maxItems"] == 2400
    assert frame_map["items"]["minimum"] == 0
    assert frame_map["items"]["maximum"] == 2399
    assert "length == containing action.frameCount" in frame_map["$comment"]
    assert "available local layer frame" in frame_map["$comment"]
    assert "null skips drawing" in frame_map["$comment"]

    label_pattern = definitions["label"]["pattern"]
    assert re.fullmatch(label_pattern, "狐狸形态")
    assert not re.fullmatch(label_pattern, "bad\x00label")
    assert not re.fullmatch(label_pattern, "bad\x7flabel")
    assert not re.fullmatch(label_pattern, "bad\x80label")


def test_domain_models_are_immutable_and_use_tuple_collections():
    layer = PetActionLayerDefinition("character", 0, 0, 96, 200, hit_test=True)
    action = PetActionDefinition("idle", "idle", "Idle", 0, layers=(layer,))
    atlas = PetAtlasDefinition("character", Path("character.webp"), 192, 208)
    form = PetFormDefinition(
        "defaultHuman", "Default", "idle", "moveRight", "moveLeft", None, "idle", ("idle",)
    )
    autoplay = PetAutoplayDefinition("common", 1, 1000, 2000, ("global",))
    transformation = PetTransformationDefinition(
        "change", "Change", "defaultHuman", "animal", "enter", (), "exit", 1000, 2000, True, autoplay
    )
    cooldown = PetCooldownGroupDefinition("global", 1000)
    step = PetSequenceStep("idle", 1, 0, "defaultHuman", True)
    sequence = PetSequenceDefinition("spell", "Spell", True, (step,), autoplay)

    assert action.layers == (layer,)
    assert atlas.path == Path("character.webp")
    assert form.interaction_actions == ("idle",)
    assert transformation.autoplay is autoplay
    assert cooldown.cooldown_ms == 1000
    assert sequence.steps == (step,)
    with pytest.raises(AttributeError):
        layer.hit_test = False


def test_registry_loads_forms_layers_transformations_and_sequences(tmp_path: Path):
    directory = _write_valid_pack(tmp_path / "pets", "fixtureV4")

    definition = PetRegistry(tmp_path / "pets", None).refresh().by_id("fixtureV4")

    assert definition.default_form == "foxEaredHuman"
    assert tuple(item.key for item in definition.atlases) == ("character", "effects")
    assert definition.actions[0].layers[0].hit_test is True
    assert definition.transformations[0].autoplay.bucket == "commonTransform"
    assert definition.sequences[0].steps[0].safe_stop_after is True
    assert directory.joinpath("character.webp").is_file()


def test_registry_preserves_non_first_icon_atlas(tmp_path: Path):
    manifest = _valid_manifest()
    manifest["iconFrame"]["atlas"] = "effects"

    definition = _write_and_refresh(tmp_path, manifest).by_id("fixtureV4")

    assert definition.icon_atlas == "effects"


def test_registry_parses_explicit_flight_actions(tmp_path: Path):
    manifest = _valid_manifest()
    manifest["actions"]["moveRight"].update(
        takeoffAction="transformEnter", landAction="transformExit"
    )
    snapshot = _write_and_refresh(tmp_path, manifest)

    assert snapshot.issues == ()
    actions = {action.key: action for action in snapshot.pets[0].actions}
    assert actions["moveRight"].takeoff_action == "transformEnter"
    assert actions["moveRight"].land_action == "transformExit"
    assert actions["moveLeft"].takeoff_action is None
    assert actions["moveLeft"].land_action is None


@pytest.mark.parametrize(
    ("action", "field", "value", "error"),
    (
        ("moveRight", "takeoffAction", None, "must be a safe action id"),
        ("moveRight", "landAction", 7, "must be a safe action id"),
        ("moveRight", "takeoffAction", "missing", "references an unknown action"),
        ("moveRight", "landAction", "idle", "must reference a finite interaction"),
        ("idle", "takeoffAction", "spell", "requires role move"),
    ),
)
def test_registry_rejects_invalid_explicit_flight_actions(
    tmp_path: Path, action: str, field: str, value: object, error: str
):
    manifest = _valid_manifest()
    manifest["actions"][action][field] = value
    snapshot = _write_and_refresh(tmp_path, manifest)

    assert snapshot.pets == ()
    assert snapshot.issues[0].message == f"actions.{action}.{field} {error}"


def test_registry_uses_label_limits_for_display_name(tmp_path: Path):
    manifest = _valid_manifest()
    manifest["displayName"] = "V" * 80

    definition = _write_and_refresh(tmp_path, manifest).by_id("fixtureV4")

    assert definition.display_name == "V" * 80


def test_registry_accepts_schema_valid_camel_case_pet_id(tmp_path: Path):
    manifest = _valid_manifest()
    manifest["id"] = "foxPet"

    snapshot = _write_and_refresh(tmp_path, manifest)

    assert snapshot.by_id("foxPet").pet_id == "foxPet"
    assert snapshot.issues == ()


def test_registry_accepts_frame_map_indices_beyond_action_frame_count(
    tmp_path: Path,
):
    manifest = _valid_manifest()
    manifest["actions"]["spell"]["frameCount"] = 2
    manifest["actions"]["spell"]["layers"][0]["frameMap"] = [2, 3]

    snapshot = _write_and_refresh(tmp_path, manifest)

    assert snapshot.issues == ()
    definition = snapshot.by_id("fixtureV4")
    spell = next(action for action in definition.actions if action.key == "spell")
    assert spell.layers[0].frame_map == (2, 3)


@pytest.mark.parametrize("pet_id", ("fox_pet", "FoxPet"))
def test_registry_rejects_pet_id_outside_schema_grammar(
    tmp_path: Path, pet_id: str
):
    manifest = _valid_manifest()
    manifest["id"] = pet_id

    snapshot = _write_and_refresh(tmp_path, manifest)

    assert snapshot.pets == ()
    assert "invalid pet id" in snapshot.issues[0].message


def _remove_character_atlas(directory: Path) -> None:
    directory.joinpath("character.webp").unlink()


def _make_atlas_total_too_large(directory: Path) -> None:
    with directory.joinpath("character.webp").open("wb") as stream:
        stream.seek(8192 * 1024 * 1024)
        stream.write(b"x")


def test_registry_accepts_manifest_up_to_1024_kib(tmp_path):
    pack = _write_pack(tmp_path, "largeManifest")
    manifest = pack / "pet.json"
    with manifest.open("ab") as stream:
        stream.write(b" " * (1024 * 1024 - stream.tell()))

    definition = PetRegistry._load_definition(pack, is_bundled=False)
    assert definition.pet_id == "largeManifest"

    with manifest.open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(ValueError, match="maximum 1024 KiB"):
        PetRegistry._load_definition(pack, is_bundled=False)


def _add_mismatched_sequence_autoplay(pack: dict[str, object]) -> None:
    transformation = pack["transformations"]["becomeWhiteFox"]
    autoplay = dict(transformation["autoplay"])
    autoplay["maxDelayMs"] = 3000
    pack["sequences"]["spellSequence"]["autoplay"] = autoplay


@pytest.mark.parametrize(
    ("mutate", "prepare_directory", "message"),
    (
        (
            lambda pack: pack["atlases"]["character"].update(
                path="nested/character.webp"
            ),
            None,
            "bare WebP filename",
        ),
        (
            lambda pack: pack["atlases"]["character"].update(
                path="../character.webp"
            ),
            None,
            "bare WebP filename",
        ),
        (lambda pack: None, _remove_character_atlas, "atlas file is missing"),
        (
            lambda pack: pack["actions"]["idle"]["layers"][0].update(
                atlas="missing"
            ),
            None,
            "unknown atlas",
        ),
        (
            lambda pack: pack["actions"]["idle"]["layers"].append(
                dict(pack["actions"]["idle"]["layers"][0])
            ),
            None,
            "exactly one hitTest layer",
        ),
        (lambda pack: pack.update(defaultForm="missing"), None, "unknown defaultForm"),
        (
            lambda pack: pack["forms"]["foxEaredHuman"].update(interactionActions=[]),
            None,
            "interactionActions",
        ),
        (
            lambda pack: pack["forms"]["foxEaredHuman"].update(
                representativeAction="missing"
            ),
            None,
            "unknown action",
        ),
        (
            lambda pack: pack["sequences"]["spellSequence"]["steps"][0].update(
                action="missing"
            ),
            None,
            "unknown action",
        ),
        (
            lambda pack: pack["transformations"]["becomeWhiteFox"].update(
                toForm="missing"
            ),
            None,
            "unknown form",
        ),
        (
            lambda pack: pack["transformations"]["becomeWhiteFox"][
                "autoplay"
            ].update(cooldownGroups=["missing"]),
            None,
            "unknown cooldown group",
        ),
        (
            lambda pack: pack["forms"]["foxEaredHuman"].update(
                moveRightAction="spell"
            ),
            None,
            "default form must define idle and both move directions",
        ),
        (
            lambda pack: pack["actions"]["gaze"].update(frameCount=15),
            None,
            "16, 32, or 64 frames",
        ),
        (
            lambda pack: pack["actions"]["spell"].update(
                role="burstMove",
                direction="right",
                travelDistanceRatio=10**400,
            ),
            None,
            "travelDistanceRatio must be 0.05 through 1",
        ),
        (
            lambda pack: pack["forms"]["whiteFox"].update(gazeAction="gaze"),
            None,
            "only the default form may define gazeAction",
        ),
        (
            lambda pack: pack["actions"]["spell"]["layers"][0].update(
                frameMap=[0, 1]
            ),
            None,
            "frameMap length must match frameCount",
        ),
        (
            lambda pack: pack["actions"]["spell"]["layers"][0].update(
                frameMap=[0, 1, 2, 2400]
            ),
            None,
            "frameMap entries must be null or integers from 0 through 2399",
        ),
        (_add_mismatched_sequence_autoplay, None, "autoplay bucket definitions must match"),
        (
            lambda pack: pack["sequences"]["spellSequence"]["steps"][0].update(
                action="spellSequence"
            ),
            None,
            "sequence steps may reference actions only",
        ),
        (
            lambda pack: pack["transformations"]["becomeWhiteFox"].update(
                fromForm="whiteFox"
            ),
            None,
            "a peer transformation must connect two different forms",
        ),
        (
            lambda pack: pack["transformations"]["becomeWhiteFox"].update(
                minDurationMs=3000
            ),
            None,
            "minDurationMs cannot exceed maxDurationMs",
        ),
        (lambda pack: None, _make_atlas_total_too_large, "8192 MiB"),
        (
            lambda pack: pack.update(description="unsafe\ndescription"),
            None,
            "description contains control characters",
        ),
    ),
)
def test_registry_rejects_incoherent_references(
    tmp_path: Path, mutate, prepare_directory, message: str
):
    manifest = _valid_manifest()
    mutate(manifest)

    snapshot = _write_and_refresh(tmp_path, manifest, prepare_directory)

    assert snapshot.pets == ()
    assert message in snapshot.issues[0].message


def test_single_form_pack_defaults_optional_collections(tmp_path):
    manifest = dynamic_manifest()
    directory = write_manifest(tmp_path, manifest)
    write_fixture_atlases(directory, manifest)
    [definition] = PetRegistry(tmp_path, None).refresh().pets
    assert definition.default_form == "default"
    assert definition.transformations == definition.cooldown_groups == definition.sequences == ()
    assert definition.gaze_anchor_ratio == (0.5, 0.5)


@pytest.mark.parametrize("old_version", [2, 3])
def test_registry_rejects_bare_retired_manifest_before_atlas_validation(tmp_path, old_version):
    directory = tmp_path / "former"
    directory.mkdir()
    (directory / "pet.json").write_text(json.dumps({
        "id": "former", "displayName": "Former", "spriteVersionNumber": old_version,
        "spritesheetPath": "spritesheet.webp"
    }))
    snapshot = PetRegistry(tmp_path, None).refresh()
    assert not snapshot.pets
    assert "unsupported sprite version" in snapshot.issues[0].message


def test_registry_discovers_bundled_and_user_pets_and_creates_user_root(tmp_path: Path):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user-pets"
    _write_pack(bundled, "shiyi")
    _write_pack(bundled, "ziling")
    _write_pack(user, "newPet")

    snapshot = PetRegistry(bundled, user).refresh()

    assert user.is_dir()
    assert snapshot.choices == (
        ("shiyi", "Shiyi"),
        ("ziling", "Ziling"),
        ("newPet", "Newpet"),
    )
    assert snapshot.by_id("newPet").is_bundled is False
    assert snapshot.by_id("newPet").icon_frame == (0, 0)
    assert dict(
        (definition.action_id, definition.label)
        for definition in snapshot.by_id("newPet").actions
    )["hello"] == "点头回应"
    assert snapshot.by_id("shiyi").is_bundled is True
    assert snapshot.issues == ()


def test_registry_keeps_bundled_pets_when_user_root_cannot_be_created(tmp_path: Path):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user-pets"
    _write_pack(bundled, "shiyi")
    user.write_text("not a directory", encoding="utf-8")

    snapshot = PetRegistry(bundled, user).refresh()

    assert snapshot.choices == (("shiyi", "Shiyi"),)
    assert not snapshot.scan_complete
    assert len(snapshot.issues) == 1
    assert snapshot.issues[0].pet_directory == user


def test_registry_rejects_duplicate_unsafe_and_unsupported_user_packs(tmp_path: Path):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user-pets"
    _write_pack(bundled, "shiyi")
    _write_pack(user, "shiyi")
    _write_pack(user, "bad_id", manifest_id="Bad Pet")
    _write_pack(user, "old_format", sprite_version=1)
    escaped = _write_pack(user, "escaped", spritesheet_path="../outside.webp")
    (escaped.parent / "outside.webp").write_bytes(b"outside")

    snapshot = PetRegistry(bundled, user).refresh()

    assert snapshot.choices == (("shiyi", "Shiyi"),)
    messages = "\n".join(issue.message for issue in snapshot.issues)
    assert "duplicate pet id" in messages
    assert "invalid pet id" in messages
    assert "unsupported sprite version" in messages
    assert "bare WebP filename" in messages


def test_registry_requires_canonical_lowercase_id_and_directory(tmp_path: Path):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user-pets"
    _write_pack(bundled, "shiyi")
    _write_pack(user, "Upper", manifest_id="Upper")

    snapshot = PetRegistry(bundled, user).refresh()

    assert snapshot.choices == (("shiyi", "Shiyi"),)
    assert "invalid pet id" in snapshot.issues[0].message


def test_registry_requires_directory_to_match_safe_case_sensitive_manifest_id(tmp_path):
    _write_pack(tmp_path, "foxPet", manifest_id="foxpet")
    snapshot = PetRegistry(tmp_path, None).refresh()
    assert snapshot.pets == ()
    assert "directory" in snapshot.issues[0].message


@pytest.mark.parametrize("sprite_version", (None, True, 4.0, "4", [], {}, 1, 2, 3, 5))
def test_registry_quarantines_malformed_or_unsupported_sprite_versions(
    tmp_path: Path, sprite_version
):
    root = tmp_path / "pets"
    _write_pack(root, "badversion", sprite_version=sprite_version)

    snapshot = PetRegistry(root, None).refresh()

    assert snapshot.pets == ()
    assert len(snapshot.issues) == 1


def test_registry_accepts_valid_icon_frame_and_rejects_invalid_values(tmp_path: Path):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user-pets"
    _write_pack(bundled, "shiyi", icon_frame={"atlas": "character", "row": 3, "column": 1})
    _write_pack(user, "badBool", icon_frame={"atlas": "character", "row": True, "column": 0})
    _write_pack(user, "badColumn", icon_frame={"atlas": "character", "row": 0, "column": -1})
    _write_pack(user, "badShape", icon_frame=[0, 0])

    snapshot = PetRegistry(bundled, user).refresh()

    assert snapshot.by_id("shiyi").icon_frame == (3, 1)
    assert snapshot.choices == (("shiyi", "Shiyi"),)
    assert len(snapshot.issues) == 3
    assert all("iconFrame" in issue.message for issue in snapshot.issues)


def test_registry_loads_action_names_timing_mirroring_and_burst_metadata(tmp_path):
    manifest = dynamic_manifest()
    manifest["actions"]["hello"].update(label="挥手问候", autoplayWeight=3)
    manifest["actions"]["walkRight"]["autoplayWeight"] = 0
    directory = write_manifest(tmp_path, manifest)
    write_fixture_atlases(directory, manifest)
    snapshot = PetRegistry(tmp_path, None).refresh()
    assert snapshot.issues == ()
    actions = {item.action_id: item for item in snapshot.pets[0].actions}
    assert (actions["hello"].label, actions["hello"].autoplay_weight) == ("挥手问候", 3)
    assert actions["walkRight"].autoplay_weight == 0
    assert actions["rest"].role is ActionRole.IDLE
    assert actions["walkRight"].spec.frame_count == 5
    assert actions["walkRight"].spec.frame_durations == (80, 90, 100, 90, 80)
    assert actions["walkLeft"].mirror_of == "walkRight"
    assert actions["dashRight"].role is ActionRole.BURST_MOVE
    assert actions["dashRight"].travel_start_frame == 3
    assert actions["dashRight"].travel_end_frame == 6
    assert actions["dashRight"].cooldown_ms == 45000
    assert actions["dashRight"].min_distance == 280
    for key in ("dashRight", "dashLeft"):
        assert actions[key].travel_distance_ratio == 0.5
        assert actions[key].max_vertical_ratio == 0.1
    assert actions["hello"].autoplay_group == "quiet"


def test_registry_allows_long_action_and_showcase_opt_out(tmp_path):
    manifest = dynamic_manifest()
    entry = manifest["actions"]["manualShowcase"]
    del entry["frameMs"]
    entry.update(frameCount=448, frameDurations=[33] * 447 + [34])
    manifest["atlases"]["character"].update(cellWidth=8, cellHeight=8)
    directory = write_manifest(tmp_path, manifest)
    write_fixture_atlases(directory, manifest)
    snapshot = PetRegistry(tmp_path, None).refresh()
    assert snapshot.issues == ()
    actions = {item.key: item for item in snapshot.pets[0].actions}
    assert actions["manualShowcase"].spec.frame_count == 448
    assert not actions["manualShowcase"].include_in_showcase
    assert actions["hello"].include_in_showcase


@pytest.mark.parametrize(("key", "changes", "message"), [
    ("hello", {"frameCount": 2401}, "frameCount"),
    ("hello", {"includeInShowcase": 0}, "includeInShowcase"),
    ("walkRight", {"frameDurations": [80, 90]}, "frameDurations"),
    ("hello", {"autoplayGroup": "unsafe group"}, "autoplayGroup"),
    ("walkRight", {"autoplayGroup": "movement"}, "autoplayGroup"),
    ("hello", {"label": "挥手\n问候"}, "label"),
    ("hello", {"autoplayWeight": True}, "autoplayWeight"),
    ("rest", {"autoplayWeight": 2}, "autoplayWeight"),
])
def test_registry_rejects_unsafe_action_metadata(tmp_path, key, changes, message):
    manifest = dynamic_manifest()
    manifest["actions"][key].update(changes)
    write_manifest(tmp_path, manifest)
    snapshot = PetRegistry(tmp_path, None).refresh()
    assert snapshot.pets == ()
    assert message in snapshot.issues[0].message


@pytest.mark.parametrize("count", [16, 32, 64, 24, 448])
def test_registry_limits_only_gaze_to_supported_angular_densities(tmp_path, count):
    manifest = _valid_manifest()
    manifest["actions"]["gaze"]["frameCount"] = count
    snapshot = _write_and_refresh(tmp_path, manifest)
    if count in (16, 32, 64):
        assert snapshot.issues == ()
        gaze = next(action for action in snapshot.pets[0].actions if action.role is ActionRole.GAZE)
        assert gaze.spec.frame_count == count
    else:
        assert not snapshot.pets
        assert "16, 32, or 64" in snapshot.issues[0].message


def _progressive_manifest():
    manifest = _valid_manifest()
    state = manifest["transformations"]["becomeWhiteFox"]
    state.update(minDurationMs=30000, maxDurationMs=90000, rampDurationMs=30000,
                 exitChanceAfterMin=5, exitChanceAfterRamp=25, avoidResidentRepeat=True)
    actions = manifest["actions"]
    actions["whiteFoxStretch"] = dict(actions["whiteFoxRest"], label="Stretch")
    for key in ("whiteFoxRest", "whiteFoxStretch", "transformExit"):
        actions[key]["showInMenu"] = False
    state["residentActions"] = [{"action": "whiteFoxRest", "weight": 70},
                                {"action": "whiteFoxStretch", "weight": 30}]
    return manifest


def test_registry_preserves_resident_weights_and_exit_curve(tmp_path):
    snapshot = _write_and_refresh(tmp_path, _progressive_manifest())
    assert snapshot.issues == ()
    [change] = snapshot.pets[0].transformations
    assert [(entry.action_id, entry.weight) for entry in change.resident_actions] == [
        ("whiteFoxRest", 70), ("whiteFoxStretch", 30)]
    assert (change.min_duration_ms, change.ramp_duration_ms, change.max_duration_ms) == (30000, 30000, 90000)
    assert (change.exit_chance_after_min, change.exit_chance_after_ramp, change.avoid_resident_repeat) == (5, 25, True)


@pytest.mark.parametrize("metadata", [{"showInMenu": True}, {"autoplayWeight": 1}])
def test_progressive_residents_are_hidden_and_excluded_from_random_actions(tmp_path, metadata):
    manifest = _progressive_manifest()
    manifest["actions"]["whiteFoxRest"].update(metadata)
    snapshot = _write_and_refresh(tmp_path, manifest)
    assert not snapshot.pets
    assert "hidden with autoplayWeight 0" in snapshot.issues[0].message


@pytest.mark.parametrize("changes", [
    {"rampDurationMs": 500},
    {"exitChanceAfterMin": True, "rampDurationMs": 500, "exitChanceAfterRamp": 40},
    {"exitChanceAfterMin": 41, "rampDurationMs": 500, "exitChanceAfterRamp": 40},
    {"exitChanceAfterMin": 5, "rampDurationMs": 1500, "exitChanceAfterRamp": 40},
    {"avoidResidentRepeat": 1},
    {"enterAction": "missing"},
])
def test_registry_rejects_incoherent_exit_curves_and_unknown_entries(tmp_path, changes):
    manifest = _valid_manifest()
    manifest["transformations"]["becomeWhiteFox"].update(changes)
    snapshot = _write_and_refresh(tmp_path, manifest)
    assert not snapshot.pets
    assert len(snapshot.issues) == 1


@pytest.mark.parametrize("anchor", [None, [], {"x": 1}, {"x": -0.1, "y": 0.5},
                                   {"x": 1, "y": True}, {"x": 1.1, "y": 1}])
def test_registry_rejects_invalid_gaze_anchor(tmp_path, anchor):
    manifest = dynamic_manifest()
    manifest["gazeAnchorRatio"] = anchor
    write_manifest(tmp_path, manifest)
    snapshot = PetRegistry(tmp_path, None).refresh()
    assert not snapshot.pets
    assert "gazeAnchorRatio" in snapshot.issues[0].message


def test_registry_validator_quarantines_bad_pack_without_hiding_good_pets(tmp_path: Path):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user-pets"
    _write_pack(bundled, "shiyi")
    _write_pack(user, "broken")

    def validate(definition):
        if definition.pet_id == "broken":
            raise ValueError("spritesheet could not be decoded")

    snapshot = PetRegistry(bundled, user, validator=validate).refresh()

    assert snapshot.choices == (("shiyi", "Shiyi"),)
    assert len(snapshot.issues) == 1
    assert snapshot.issues[0].pet_directory == user / "broken"
    assert "spritesheet could not be decoded" in snapshot.issues[0].message
    assert snapshot.unavailable_pet_ids == frozenset()


@pytest.mark.parametrize("use_preview_cache", [False, True])
def test_registry_returns_only_selected_validation_result(tmp_path: Path, use_preview_cache):
    bundled = tmp_path / "bundled"
    for pet_id in ("broken", "first", "shiyi", "third"):
        _write_pack(bundled, pet_id)

    class ValidatedPet:
        def __init__(self, pet_id):
            self.pet_id = pet_id

    calls = []
    results = {}

    def validate(definition):
        pet_id = definition.pet_id
        calls.append(pet_id)
        if pet_id == "broken":
            raise ValueError("bad image")
        result = ValidatedPet(pet_id)
        results[pet_id] = weakref.ref(result)
        return result

    cache = tmp_path / "previews" if use_preview_cache else None
    registry = PetRegistry(bundled, None, validator=validate, preview_cache_dir=cache)
    previous = registry.snapshot
    snapshot, selected = registry.refresh_with_selected(("broken", "SHIYI"), publish=False)

    assert calls == ["broken", "first", "shiyi", "third"]
    assert registry.snapshot is previous
    assert snapshot.by_id("broken") is None
    assert selected is results["shiyi"]()
    assert selected.pet_id == "shiyi"
    assert results["first"]() is None
    assert results["third"]() is None
    assert snapshot.issues[0].message == "bad image"
    assert cache is None or not cache.exists()
    registry.publish_snapshot(snapshot)
    assert registry.snapshot is snapshot


def test_registry_reuses_exact_case_match_ahead_of_folded_match(tmp_path: Path):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    _write_pack(bundled, "mixedcase")
    _write_valid_pack(user, "mixedCase")

    registry = PetRegistry(bundled, user, validator=lambda pet: pet)
    snapshot, selected = registry.refresh_with_selected(("mixedCase",))

    assert selected is snapshot.by_id("mixedCase")
    assert selected.pet_id == "mixedCase"


def test_startup_only_decodes_selected_and_fills_preview_cache_later(tmp_path, monkeypatch):
    root = tmp_path / "pets"
    for pet_id in ("peer", "selected", "third"):
        _write_pack(root, pet_id)
    broken = _write_pack(root, "broken")
    (broken / "spritesheet.webp").write_bytes(b"invalid header")
    cache = tmp_path / "previews"
    inspected = []
    decoded = []
    inspect_atlases = _animation_atlas._inspect_atlases
    decode = _animation_atlas._decode_atlas_image

    def inspect(definition, icon_atlas):
        inspected.append(definition.pet_id)
        return inspect_atlases(definition, icon_atlas)

    def decode_atlas(atlas, dimensions):
        decoded.append(atlas.path.parent.name)
        return decode(atlas, dimensions)

    monkeypatch.setattr(pet_registry, "_inspect_atlases", inspect)
    monkeypatch.setattr(_animation_atlas, "_inspect_atlases", inspect)
    monkeypatch.setattr(_animation_atlas, "_decode_atlas_image", decode_atlas)
    registry = PetRegistry(root, None, preview_cache_dir=cache)
    snapshot, catalog = registry.refresh_with_selected(("selected",))

    assert catalog.pet_id == "selected"
    assert inspected == ["broken", "peer", "selected", "third"]
    assert decoded == ["selected"]
    assert snapshot.issues[0].pet_directory == broken
    assert snapshot.previews.get("selected") is not None
    assert snapshot.previews.get("peer") is None
    assert snapshot.previews.get("third") is None
    assert len(list(cache.glob("*.png"))) == 1

    snapshot.previews.warm_next()
    assert decoded == ["selected", "peer"]
    assert snapshot.previews.has_pending
    assert snapshot.previews.get("third") is None
    assert snapshot.previews.ensure("third") is not None
    assert not snapshot.previews.has_pending
    assert decoded == ["selected", "peer", "third"]
    assert len(list(cache.glob("*.png"))) == 3

    inspected.clear()
    decoded.clear()
    next_registry = PetRegistry(root, None, preview_cache_dir=cache)
    warm, catalog = next_registry.refresh_with_selected(("selected",))
    assert inspected == ["broken", "peer", "selected", "third"]
    assert decoded == ["selected"]
    assert not warm.previews.has_pending
    rgba = QImage.Format.Format_RGBA8888
    for pet in warm.pets:
        expected = snapshot.previews.get(pet.pet_id)
        actual = warm.previews.get(pet.pet_id)
        assert actual.color == expected.color
        assert actual.avatar.convertToFormat(rgba) == expected.avatar.convertToFormat(rgba)
        assert actual.figure.convertToFormat(rgba) == expected.figure.convertToFormat(rgba)
    fallback = next_registry.load_inspected_catalog(warm, warm.by_id("third"))
    assert fallback.pet_id == "third"
    assert inspected == ["broken", "peer", "selected", "third"]
    assert decoded == ["selected", "third"]


@pytest.mark.parametrize("changed_file", ["pet.json", "spritesheet.webp"])
def test_preview_cache_invalidates_on_same_size_pack_edit(tmp_path, changed_file):
    root = tmp_path / "pets"
    peer = _write_pack(root, "peer")
    _write_pack(root, "selected")
    registry = PetRegistry(root, None, preview_cache_dir=tmp_path / "previews")
    cold, _ = registry.refresh_with_selected(("selected",))
    assert cold.previews.ensure("peer") is not None

    path = peer / changed_file
    original = path.stat()
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns + 2_000_000_000))
    current, _ = registry.refresh_with_selected(("selected",))
    assert current.previews.get("peer") is None
    assert current.previews.has_pending
    assert current.previews.ensure("peer") is not None

    warm, _ = registry.refresh_with_selected(("selected",))
    assert warm.previews.get("peer") is not None
    assert not warm.previews.has_pending


def test_row_strip_preview_cache_tracks_the_selected_icon_file(tmp_path):
    root = tmp_path / "pets"
    manifest = dynamic_manifest("peer")
    manifest["iconFrame"] = {"atlas": "character", "row": 1, "column": 0}
    strips = [f"row{row}.webp" for row in range(4)]
    manifest["atlases"]["character"].update(path=strips[0], rowStrips=strips)
    peer = write_manifest(root, manifest)
    atlas = dynamic_atlas()
    for row, filename in enumerate(strips):
        strip = atlas.copy(0, row * 208, atlas.width(), 208)
        assert strip.save(str(peer / filename), "WEBP")
    _write_pack(root, "selected")
    registry = PetRegistry(root, None, preview_cache_dir=tmp_path / "previews")
    cold, _ = registry.refresh_with_selected(("selected",))
    assert cold.previews.ensure("peer") is not None

    # The legacy atlas path aliases row zero, but the preview reads row one.
    for row, expect_cached in ((0, True), (1, False)):
        strip_path = peer / strips[row]
        previous = strip_path.stat()
        os.utime(strip_path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000_000))
        current, _ = registry.refresh_with_selected(("selected",))
        assert (current.previews.get("peer") is not None) == expect_cached
    assert current.previews.ensure("peer") is not None


def test_deferred_preview_does_not_write_cache_after_pack_changes(tmp_path):
    root = tmp_path / "pets"
    peer = _write_pack(root, "peer")
    _write_pack(root, "selected")
    cache = tmp_path / "previews"
    registry = PetRegistry(root, None, preview_cache_dir=cache)
    cold, _ = registry.refresh_with_selected(("selected",))

    manifest = peer / "pet.json"
    manifest.write_bytes(manifest.read_bytes() + b"\n")
    cold.previews.warm_next()

    assert len(list(cache.glob("*.png"))) == 1
    refreshed, _ = registry.refresh_with_selected(("selected",))
    assert refreshed.previews.get("peer") is None
    assert refreshed.previews.ensure("peer") is not None
    assert len(list(cache.glob("*.png"))) == 2


@pytest.mark.parametrize("changed_file", ["pet.json", "spritesheet.webp"])
def test_preview_cache_stamps_are_bound_to_the_startup_inspection(tmp_path, monkeypatch, changed_file):
    root = tmp_path / "pets"
    selected = _write_pack(root, "selected")
    cache = tmp_path / "previews"
    registry = PetRegistry(root, None, preview_cache_dir=cache)
    inspect = pet_registry._inspect_atlases
    path = selected / changed_file

    def inspect_then_edit(definition, icon_atlas):
        result = inspect(definition, icon_atlas)
        original = path.stat()
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns + 2_000_000_000))
        return result

    with monkeypatch.context() as context:
        context.setattr(pet_registry, "_inspect_atlases", inspect_then_edit)
        raced, _ = registry.refresh_with_selected(("selected",))

    assert raced.previews.get("selected") is not None
    assert not list(cache.glob("*.png"))
    registry.refresh_with_selected(("selected",))
    assert len(list(cache.glob("*.png"))) == 1


def test_explicit_refresh_still_decodes_cached_pets_to_validate_them(tmp_path, monkeypatch):
    root = tmp_path / "pets"
    peer = _write_pack(root, "peer")
    _write_pack(root, "selected")
    registry = PetRegistry(root, None, preview_cache_dir=tmp_path / "previews")
    cold, _ = registry.refresh_with_selected(("selected",))
    assert cold.previews.ensure("peer") is not None
    decode = _animation_atlas._decode_atlas_image

    def decode_atlas(atlas, dimensions):
        if atlas.path.parent == peer:
            raise ValueError("bad image data")
        return decode(atlas, dimensions)

    monkeypatch.setattr(_animation_atlas, "_decode_atlas_image", decode_atlas)
    refreshed, catalog = registry.refresh_with_selected(("selected",), validate_all=True)

    assert catalog.pet_id == "selected"
    assert refreshed.by_id("peer") is None
    assert [issue.pet_directory for issue in refreshed.issues] == [peer]


def test_startup_falls_back_in_preference_order_when_selected_icon_is_empty(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    _write_pack(bundled, "mixedcase")
    _write_pack(bundled, "other")
    broken = _write_pack(user, "mixedCase")
    image = dynamic_atlas()
    image.setPixelColor(5, 5, QColor(0, 0, 0, 0))
    assert image.save(str(broken / "spritesheet.webp"), "WEBP")
    decode = _animation_atlas._decode_atlas_image
    decoded = []

    def decode_atlas(atlas, dimensions):
        decoded.append(atlas.path.parent.name)
        return decode(atlas, dimensions)

    monkeypatch.setattr(_animation_atlas, "_decode_atlas_image", decode_atlas)
    registry = PetRegistry(bundled, user, preview_cache_dir=tmp_path / "previews")
    snapshot, catalog = registry.refresh_with_selected(("mixedCase", "other"))

    assert decoded == ["mixedCase", "mixedcase"]
    assert catalog.pet_id == "mixedcase"
    assert {pet.pet_id for pet in snapshot.pets} == {"mixedcase", "other"}
    assert snapshot.issues[0].pet_directory == broken
    assert "iconFrame must select a visible atlas cell" in snapshot.issues[0].message
    assert snapshot.previews.get("other") is None


def test_startup_tries_user_pack_if_bundled_pack_with_same_id_fails(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    broken = _write_pack(bundled, "selected")
    valid = _write_pack(user, "selected")
    decode = _animation_atlas._decode_atlas_image

    def decode_atlas(atlas, dimensions):
        if atlas.path.parent == broken:
            raise ValueError("bad image data")
        return decode(atlas, dimensions)

    monkeypatch.setattr(_animation_atlas, "_decode_atlas_image", decode_atlas)
    registry = PetRegistry(bundled, user, preview_cache_dir=tmp_path / "previews")
    snapshot, catalog = registry.refresh_with_selected(("selected",))

    assert catalog.pet_id == "selected"
    assert snapshot.by_id("selected").manifest_path == valid / "pet.json"
    assert [issue.pet_directory for issue in snapshot.issues] == [broken]


def test_optional_preview_cache_failure_does_not_hide_valid_pet(tmp_path):
    root = tmp_path / "pets"
    _write_pack(root, "selected")
    cache = tmp_path / "not-a-directory"
    cache.write_bytes(b"fixture")

    snapshot, catalog = PetRegistry(root, None, preview_cache_dir=cache).refresh_with_selected(("selected",))

    assert catalog.pet_id == "selected"
    assert snapshot.issues == ()
    assert snapshot.previews.get("selected") is not None


def test_registry_refuses_pack_without_exit_before_validating_atlas(tmp_path: Path):
    fixture = Path(__file__).parent / "fixtures" / "pets" / "multiformV4"
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    shutil.copytree(resource_root() / "pets" / "shiyi", bundled / "shiyi")
    broken = user / fixture.name
    shutil.copytree(fixture, broken)
    manifest_path = broken / "pet.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["transformations"] = {}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    attempted = []

    def validate(definition):
        attempted.append(definition.pet_id)
        return AnimationCatalog.load_definition(definition)

    snapshot, selected = PetRegistry(bundled, user, validator=validate).refresh_with_selected(
        ("multiformV4", "shiyi")
    )

    assert snapshot.scan_complete
    assert snapshot.by_id("multiformV4") is None
    assert snapshot.issues[0].pet_directory == broken
    assert snapshot.issues[0].message == (
        "non-default forms must have a transformation exit: smallAnimal"
    )
    assert attempted == ["shiyi"]
    assert selected.pet_id == "shiyi"


def test_registry_distinguishes_failed_root_enumeration_from_missing_pack(
    tmp_path: Path, monkeypatch
):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    _write_pack(bundled, "shiyi")
    pack = _write_pack(user, "removed")
    registry = PetRegistry(bundled, user, validator=lambda definition: definition)
    preferred_ids = ("removed", "shiyi")

    before, selected = registry.refresh_with_selected(preferred_ids)
    assert before.scan_complete
    assert selected.pet_id == "removed"
    pack.rename(tmp_path / "removed-pack")

    complete, fallback = registry.refresh_with_selected(preferred_ids)

    assert complete.scan_complete
    assert complete.issues == ()
    assert fallback.pet_id == "shiyi"
    original_iterdir = Path.iterdir

    def blocked_iterdir(path):
        if path == user:
            raise PermissionError("cannot enumerate user pets")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", blocked_iterdir)
    partial, fallback = registry.refresh_with_selected(preferred_ids, publish=False)

    assert not partial.scan_complete
    assert partial.choices == complete.choices
    assert partial.issues[0].pet_directory == user
    assert "cannot enumerate user pets" in partial.issues[0].message
    assert fallback.pet_id == "shiyi"
    assert registry.snapshot is complete


@pytest.mark.parametrize(
    ("filename", "failure", "unavailable_ids"),
    (
        ("pet.json", PermissionError, {"current"}),
        ("spritesheet.webp", PermissionError, {"current"}),
        ("pet.json", FileNotFoundError, set()),
        ("spritesheet.webp", FileNotFoundError, set()),
    ),
)
def test_registry_distinguishes_inaccessible_pack_files_from_missing_files(
    tmp_path: Path,
    monkeypatch,
    filename: str,
    failure: type[OSError],
    unavailable_ids: set[str],
):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    _write_pack(bundled, "shiyi")
    current = _write_pack(user, "current")
    _write_pack(user, "another")
    affected = current / filename
    operation = "read_text" if filename == "pet.json" else "stat"
    original = getattr(Path, operation)

    def read(path, *args, **kwargs):
        if path == affected:
            raise failure(f"cannot access {filename}")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, operation, read)
    registry = PetRegistry(bundled, user, validator=lambda definition: definition)
    snapshot, fallback = registry.refresh_with_selected(("current", "shiyi"), publish=False)

    assert snapshot.scan_complete
    assert snapshot.choices == (("shiyi", "Shiyi"), ("another", "Another"))
    assert snapshot.unavailable_pet_ids == unavailable_ids
    assert snapshot.issues[0].pet_directory == current
    assert fallback.pet_id == "shiyi"


@pytest.mark.parametrize(("pet_id", "atlas_index"), (
    ("shiyi", 0), ("ziling", 0), ("ziling", 2), ("multiformV4", 0),
))
def test_registry_distinguishes_locked_atlas_from_corrupt_or_missing_atlas(
    tmp_path: Path, pet_id: str, atlas_index: int, exclusive_read_lock
):
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    user = tmp_path / "user"
    source = (
        Path(__file__).parent / "fixtures" / "pets" / pet_id
        if pet_id == "multiformV4"
        else resource_root() / "pets" / pet_id
    )
    shutil.copytree(source, user / pet_id)
    manifest_registry = PetRegistry(bundled, user)
    definition = manifest_registry.refresh().by_id(pet_id)
    atlas = definition.atlases[atlas_index].path
    registry = PetRegistry(bundled, user, validator=AnimationCatalog.load_definition)

    with exclusive_read_lock(atlas):
        unreadable = manifest_registry.refresh()
        assert unreadable.by_id(pet_id) is None
        assert unreadable.unavailable_pet_ids == {pet_id}
        assert QImage(str(atlas)).isNull()
        with pytest.raises(OSError):
            AnimationCatalog.load_definition(definition)

        locked = registry.refresh()
        assert locked.scan_complete
        assert locked.pets == ()
        assert locked.unavailable_pet_ids == {pet_id}

    assert not QImage(str(atlas)).isNull()
    atlas.rename(tmp_path / "original.webp")
    absent = registry.refresh()
    assert absent.pets == ()
    assert absent.unavailable_pet_ids == frozenset()

    atlas.write_bytes(b"this is not a WebP image")
    corrupt = registry.refresh()
    assert corrupt.pets == ()
    assert corrupt.unavailable_pet_ids == frozenset()
    assert len(corrupt.issues) == 1
    assert "could not be decoded" in corrupt.issues[0].message


def test_real_pack_can_be_added_without_changing_product_code(tmp_path: Path):
    user = tmp_path / "pets"
    manifest = json.loads((resource_root() / "pets/shiyi/pet.json").read_text(encoding="utf-8"))
    manifest.update(id="copycat", displayName="Copycat")
    custom = write_manifest(user, manifest)
    shutil.copyfile(
        resource_root() / "pets" / "shiyi" / "spritesheet.webp",
        custom / "spritesheet.webp",
    )

    registry = PetRegistry(
        resource_root() / "pets",
        user,
        validator=AnimationCatalog.load_definition,
    )
    snapshot, catalog = registry.refresh_with_selected(("copycat", "shiyi"))

    assert {pet_id for pet_id, _ in snapshot.choices} == {
        "nangongwan",
        "shiyi",
        "songyu",
        "ziling",
        "copycat",
    }
    assert catalog.pet_id == "copycat"
    assert catalog.display_name == "Copycat"
    assert snapshot.issues == ()


def test_songyu_sequences_use_finite_cruise_actions_and_default_moves_keep_looping():
    snapshot = PetRegistry(resource_root() / "pets", None).refresh()
    definition = snapshot.by_id("songyu")
    actions = {action.key: action for action in definition.actions}
    forms = {form.key: form for form in definition.forms}
    sequences = {sequence.key: sequence for sequence in definition.sequences}

    assert forms["bell"].representative_action == "bellWave"
    assert actions["bellWave"].spec.loops == 1
    for form_key, sequence_key, cruise_key in (
        ("default", "flightSortie", "flightCruiseRight"),
        ("bell", "bellFlightSortie", "bellFlightCruiseRight"),
    ):
        move = actions[forms[form_key].move_right_action]
        cruise = actions[cruise_key]
        steps = sequences[sequence_key].steps

        assert move.spec.loops is None
        assert cruise.spec.loops == 1
        assert cruise.spec.durations == move.spec.durations
        assert cruise.layers == move.layers
        assert not cruise.show_in_menu
        assert not cruise.include_in_showcase
        assert cruise.autoplay_weight == 0
        assert all(actions[step.action_id].spec.loops is not None for step in steps)
        step_ids = [step.action_id for step in steps]
        cruise_index = step_ids.index(cruise_key)
        assert step_ids[cruise_index - 1:cruise_index + 2] == [
            move.takeoff_action,
            cruise_key,
            move.land_action,
        ]
        assert steps[cruise_index].repeat_count == 2


def test_real_dynamic_webp_is_discovered_validated_and_loaded(tmp_path):
    root = tmp_path / "pets"
    directory = write_manifest(root, dynamic_manifest())
    assert dynamic_atlas().save(str(directory / "spritesheet.webp"), "WEBP")
    snapshot, catalog = PetRegistry(root, None, validator=AnimationCatalog.load_definition).refresh_with_selected(("dynamicPet",))
    assert snapshot.issues == ()
    assert catalog.atlas_size == (1536, 832)
    assert len(catalog.rendered_frames("walkRight")) == 5
    assert len(catalog.rendered_frames("dashLeft")) == 8
