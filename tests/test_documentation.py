import json
from pathlib import Path

from pack_support import write_fixture_atlases
import re

from jsonschema import Draft202012Validator

from shiyi_desktop_pet.models import ActionRole
from shiyi_desktop_pet.pet_registry import PetRegistry


_MARKDOWN_LINK = re.compile(r"\[[^]]+\]\(([^)]+)\)")


def test_beginner_readme_names_the_installer_and_routes_each_audience(repo_root: Path):
    readme = (repo_root / "README.md").read_text(encoding="utf-8")

    assert "DesktopCompanion-3.9.1-setup.exe" in readme
    assert "普通用户" in readme
    assert "docs/新手使用指南.md" in readme
    assert "docs/添加新宠物指南.md" in readme
    assert "docs/pet-pack-format.md" in readme


def test_documentation_local_links_point_to_existing_files(repo_root: Path):
    documents = (
        repo_root / "README.md",
        repo_root / "docs" / "新手使用指南.md",
        repo_root / "docs" / "添加新宠物指南.md",
        repo_root / "docs" / "pet-pack-format.md",
        repo_root / "docs" / "development-pet-toolchain.md",
        repo_root / "tools" / "archives" / "README.md",
        repo_root / "examples" / "pet-pack-template" / "README.md",
    )

    missing: list[str] = []
    for document in documents:
        for target in _MARKDOWN_LINK.findall(document.read_text(encoding="utf-8")):
            path_text = target.split("#", 1)[0]
            if not path_text or "://" in path_text:
                continue
            if not (document.parent / path_text).resolve().exists():
                missing.append(f"{document.relative_to(repo_root)} -> {target}")

    assert missing == []


def test_pack_documentation_explains_renderability_and_zero_value_role_exceptions(
    repo_root: Path,
):
    format_guide = (repo_root / "docs" / "pet-pack-format.md").read_text(
        encoding="utf-8"
    )
    new_pet_guide = (repo_root / "docs" / "添加新宠物指南.md").read_text(
        encoding="utf-8"
    )

    assert "每一种特效质量下的每一个 action 帧" in format_guide
    assert "action <id> frame has no rendered layers" in format_guide
    assert "显式 `minDistance: 0`" in format_guide
    assert "显式 `autoplayGroup: \"\"`" in format_guide
    assert (
        "`frameMap` 字段整体显式写为 `null` 与省略该字段完全相同"
        in format_guide
    )
    assert "`frameMap` 数组中的某一项为 `null`" in format_guide
    assert "`0..2399`" in format_guide
    assert (
        "frameMap entries must be null or integers from 0 through 2399"
        in format_guide
    )
    assert "`frameMap: null` 的身体帧" not in format_guide
    assert "所有 layer 的 `frameMap` 都是 `null`" not in format_guide
    assert "上面的 pytest 命令只验证仓库自带 fixture" in new_pet_guide
    assert "用 Schema 校验自己的包" in new_pet_guide


def test_pet_pack_template_matches_runtime_manifest_contract(
    repo_root: Path, tmp_path: Path
):
    template_path = repo_root / "examples" / "pet-pack-template" / "pet.json"
    manifest = json.loads(template_path.read_text(encoding="utf-8"))
    pet_directory = tmp_path / "pets" / manifest["id"]
    pet_directory.mkdir(parents=True)
    (pet_directory / "pet.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    write_fixture_atlases(pet_directory, manifest)
    bundled_root = tmp_path / "bundled"
    bundled_root.mkdir()

    snapshot = PetRegistry(bundled_root, tmp_path / "pets").refresh()
    definition = snapshot.by_id("myPet")
    actions = {item.action_id: item for item in definition.actions}

    assert snapshot.issues == ()
    assert definition.display_name == "我的宠物"
    assert definition.sprite_version == 4
    assert actions["greet"].label == "打个招呼"
    assert actions["greet"].autoplay_weight == 3
    assert actions["greet"].role is ActionRole.INTERACTION
    assert actions["moveRight"].autoplay_weight == 19
    assert actions["moveLeft"].mirror_of == "moveRight"
    assert actions["dashRight"].role is ActionRole.BURST_MOVE


def test_pet_pack_schema_and_template_describe_dynamic_actions(repo_root: Path):
    schema_directory = repo_root / "schemas"
    assert sorted(path.name for path in schema_directory.glob("pet-pack*.schema.json")) == [
        "pet-pack.schema.json"
    ]
    schema = json.loads(
        (schema_directory / "pet-pack.schema.json").read_text(encoding="utf-8")
    )
    template = json.loads(
        (repo_root / "examples" / "pet-pack-template" / "pet.json").read_text(
            encoding="utf-8"
        )
    )
    format_guide = (repo_root / "docs" / "pet-pack-format.md").read_text(encoding="utf-8")

    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(template)
    action_set = schema["$defs"]["actions"]
    action = schema["$defs"]["action"]["properties"]
    assert (action_set["minProperties"], action_set["maxProperties"]) == (1, 128)
    assert schema["properties"]["spriteVersionNumber"]["const"] == 4
    assert "atlases" in schema["required"]
    assert "spritesheetPath" not in schema["properties"]
    assert "states" not in schema["properties"]
    assert "autoplayGroup" in action
    assert action["includeInShowcase"] == {"type": "boolean"}
    assert action["frameCount"]["maximum"] == 2400
    assert action["frameDurations"]["maxItems"] == 2400
    assert action["travelStartFrame"]["maximum"] == 2399
    assert action["travelEndFrame"]["maximum"] == 2399
    transition = schema["properties"]["formTransitionEffect"]["properties"]
    assert transition["swapFrame"]["maximum"] == 2399
    assert schema["$defs"]["atlas"]["properties"]["rowStrips"]["maxItems"] == 256
    assert "includeInShowcase" in format_guide
    assert "1–2400" in format_guide
    assert "1–256 个互不重复的 WebP" in format_guide
    assert "16、32 或 64" in format_guide
    assert "gazeAnchorRatio" in format_guide
    assert "avoidResidentRepeat" in format_guide
    assert template["spriteVersionNumber"] == 4
    assert {entry["role"] for entry in template["actions"].values()} >= {
        "idle",
        "move",
        "interaction",
        "burstMove",
    }


def test_v246_rooftop_timing_documentation_matches_resource_contract(repo_root: Path):
    expected = "最短 25 秒、渐变 20 秒、最长 60 秒"
    manual_qa = (repo_root / "docs" / "manual-qa-v2.4.6.md").read_text(
        encoding="utf-8"
    )
    changelog = (repo_root / "CHANGELOG.md").read_text(encoding="utf-8")
    format_guide = (repo_root / "docs" / "pet-pack-format.md").read_text(
        encoding="utf-8"
    )

    assert expected in manual_qa
    assert "最短驻留由 20 秒提高到 25 秒" in changelog
    assert '"minDurationMs": 25000' in format_guide
    assert '"rampDurationMs": 20000' in format_guide
    assert '"maxDurationMs": 60000' in format_guide
    assert "30–90 秒" not in format_guide
