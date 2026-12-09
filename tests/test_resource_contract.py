import json
from hashlib import sha256
import os
from pathlib import Path
import wave

import jsonschema
import pytest
from PySide6.QtGui import QImage

from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.resource_locator import resource_path


FRAME_COUNTS = (7, 8, 8, 4, 5, 8, 6, 6, 6, 8, 8)


def test_bundled_manifest_matches_its_released_schema(repo_root, release_pet):
    pet_id, version = release_pet
    manifest = json.loads(resource_path(f"pets/{pet_id}/pet.json").read_text(encoding="utf-8"))
    assert (manifest["id"], manifest["spriteVersionNumber"]) == (pet_id, version)
    schema_path = repo_root / "schemas" / "pet-pack.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.validate(manifest, schema)


def alpha_count(image: QImage) -> int:
    rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
    alpha = rgba.constBits().tobytes()[3::4]
    return len(alpha) - alpha.count(0)


def test_packaged_shiyi_resource_preserves_original_action_rows_and_occupancy():
    root = "pets/shiyi"
    manifest = json.loads(resource_path(f"{root}/pet.json").read_text(encoding="utf-8"))
    assert manifest["displayName"] == "十一"
    assert manifest["description"] == "一只好奇亲人、略带呆萌气质的银黑经典虎斑猫。"
    assert manifest["defaultForm"] == "default"
    assert manifest["iconFrame"] == {"atlas": "character", "row": 0, "column": 0}
    catalog = AnimationCatalog.load_default()
    expected = [
        ("idle", "休息", 0), ("running-right", "向右奔跑", 0), ("running-left", "向左奔跑", 0),
        ("waving", "抬爪招呼", 3), ("jumping", "开心扑跳", 1), ("failed", "撒娇翻肚", 2),
        ("waiting", "乖乖等候", 3), ("running", "四处巡视", 2), ("review", "好奇观察", 3),
    ]
    for row, (key, label, weight) in enumerate(expected):
        action = catalog.definition(key)
        assert (action.layers[0].row, action.label, action.autoplay_weight) == (row, label, weight)
    atlas = QImage(str(resource_path(f"{root}/spritesheet.webp")))
    assert not atlas.isNull()
    assert (atlas.width(), atlas.height()) == (1536, 2288)
    assert atlas.hasAlphaChannel()
    for row, used in enumerate(FRAME_COUNTS):
        for column in range(8):
            cell = atlas.copy(column * 192, row * 208, 192, 208)
            assert (alpha_count(cell) > 0) is (column < used)


def test_packaged_ziling_resource_preserves_approved_atlases_and_forms():
    root = resource_path("pets/ziling/pet.json").parent
    # Preserve the approved manifest text and key order across LF and CRLF checkouts.
    manifest_text = (root / "pet.json").read_text(encoding="utf-8")
    manifest = json.loads(manifest_text)
    assert sha256(manifest_text.encode("utf-8")).hexdigest() == (
        "22d49d1c75966e16b38e8b1862395643cb3a6f84bd0c13fe7cf207777a48262b"
    )
    assert (manifest["id"], manifest["displayName"], manifest["spriteVersionNumber"]) == (
        "ziling", "紫灵", 4,
    )
    assert manifest["defaultForm"] == "default"
    assert manifest["iconFrame"] == {"atlas": "main", "row": 0, "column": 0}
    actions = manifest["actions"]
    assert len(actions) == 71
    assert sum(spec["frameCount"] for spec in actions.values()) == 1392
    assert {key: actions[key]["role"] for key in ("idle", "moveRight", "moveLeft",
                                                 "burstRight", "burstLeft")} == {
        "idle": "idle", "moveRight": "move", "moveLeft": "move",
        "burstRight": "burstMove", "burstLeft": "burstMove",
    }
    assert all(spec["role"] != "gaze" for spec in actions.values())

    expected_forms = ("default", "whiteForm", "lanternFarewell", "tiannan", "amethystDance")
    assert tuple(manifest["forms"]) == expected_forms
    assert all("gazeAction" not in form for form in manifest["forms"].values())
    assert manifest["formRotation"] == {"mode": "peerUniform"}
    assert manifest["formTransitionEffect"] == {"action": "formShiftOverlay", "swapFrame": 6}
    for form_key, prefix in zip(expected_forms, ("", "white", "farewell", "tiannan", "glamour")):
        form = manifest["forms"][form_key]
        assert form["allowWander"]
        for direction in ("Left", "Right"):
            burst = f"{prefix}Burst{direction}" if prefix else f"burst{direction}"
            assert form[f"burst{direction}Action"] == burst
            assert actions[burst]["role"] == "burstMove"
            assert actions[burst]["direction"] == direction.lower()
            assert actions[burst]["frameCount"] == 10
    assert {
        key: (change["fromForm"], change["toForm"], change["enterAction"], change["exitAction"])
        for key, change in manifest["transformations"].items()
    } == {
        "toWhite": ("default", "whiteForm", "enterWhite", "exitWhite"),
        "toFarewell": ("default", "lanternFarewell", "revealVeil", "exitFarewell"),
        "toTiannan": ("default", "tiannan", "enterTiannan", "exitTiannan"),
        "toGlamour": ("default", "amethystDance", "enterGlamour", "exitGlamour"),
    }
    assert all(change["avoidResidentRepeat"] for change in manifest["transformations"].values())
    sequences = {seq.key: seq for seq in AnimationCatalog.load_pet("ziling").sequences}
    assert {
        key: tuple(step.action_id for step in seq.steps_for("default"))
        for key, seq in sequences.items()
    } == {
        "flightSortie": ("takeoffRight", "moveRight", "landRight"),
        "dunguangDash": ("burstRight",),
        "lanternReveal": ("revealVeil", "zhengPhrase", "passVial", "exitFarewell"),
        "pavilionTea": ("enterTiannan", "serveTea", "tiannanSmile", "exitTiannan"),
        "amethystDanceShow": ("enterGlamour", "silkRibbonDance", "waistSway", "ankletStep", "exitGlamour"),
        "lotusCharmShow": ("enterGlamour", "lotusTiptoe", "charmWink", "exitGlamour"),
    }
    assert sequences["flightSortie"].current_form_action == "moveRight"
    assert sequences["dunguangDash"].current_form_action == "burstRight"
    for seq in sequences.values():
        assert seq.show_in_menu
        for form_key in expected_forms:
            steps = seq.steps_for(form_key)
            assert [step.safe_stop_after for step in steps] == [False] * (len(steps) - 1) + [True]
    for form_key in expected_forms:
        form = manifest["forms"][form_key]
        move = form["moveRightAction"]
        flight = sequences["flightSortie"].steps_for(form_key)
        assert [(step.action_id, step.repeat_count) for step in flight] == [
            (actions[move]["takeoffAction"], 1), (move, 2), (actions[move]["landAction"], 1),
        ]
        burst, = sequences["dunguangDash"].steps_for(form_key)
        assert (burst.action_id, burst.repeat_count) == (form["burstRightAction"], 1)

    cell_width, cell_height = 384, 496
    atlases = {
        "main": (
            "spritesheet.webp", 12_400, 7_744_416,
            "871798b0e1cda8f5fd7dfe982cdf07835e6ee8f61cdb899a2e345d688976da0b",
        ),
        "main2": (
            "spritesheet_2.webp", 11_904, 7_528_574,
            "bf1cd5862d983c2d9cfc7a4a9a680a20510b107e8a7b6cc9bc53f48612e62146",
        ),
        "main3": (
            "spritesheet_3.webp", 11_904, 8_313_694,
            "df87907874915defa371bb0f7eab9e02f0849d94a1e8d87e27539bcfdd8ed6d8",
        ),
        "main4": (
            "spritesheet_4.webp", 6_944, 8_025_200,
            "b5ccc2e2c72dd1f0dfb4fc1aa6fcaa75a0d15fd4fbe18a7b29e52ae6fdd08645",
        ),
    }
    assert set(manifest["atlases"]) == set(atlases)
    total_decoded_pixels = 0
    for key, (filename, height, encoded_bytes, digest) in atlases.items():
        assert manifest["atlases"][key] == {
            "path": filename, "cellWidth": cell_width, "cellHeight": cell_height,
        }
        path = root / filename
        encoded = path.read_bytes()
        assert len(encoded) == encoded_bytes
        assert sha256(encoded).hexdigest() == digest
        image = QImage(str(path))
        assert (image.width(), image.height()) == (5_376, height)
        total_decoded_pixels += image.width() * image.height()
        assert image.hasAlphaChannel()
        columns = image.width() // cell_width
        for spec in actions.values():
            layer, = spec["layers"]
            if layer["atlas"] != key:
                continue
            assert (layer["anchorX"], layer["anchorY"], layer["hitTest"]) == (192, 492, True)
            start = layer["row"] * columns + layer["startColumn"]
            for offset in range(spec["frameCount"]):
                row, column = divmod(start + offset, columns)
                cell = image.copy(column * cell_width, row * cell_height, cell_width, cell_height)
                assert alpha_count(cell) > 0
        del image
    assert total_decoded_pixels == 231_985_152


def test_packaged_ziling_audio_is_sample_synced_and_contains_only_declared_assets():
    root = resource_path("pets/ziling/pet.json").parent
    manifest = json.loads((root / "pet.json").read_bytes())
    catalog = AnimationCatalog.load_pet("ziling")
    silk = catalog.spec("silkRibbonDance")
    assert silk.durations == (200,) * 28
    assert (silk.loops, silk.hold_ms) == (1, 0)
    assert catalog.definition("silkRibbonDance").audio_path == root / "audio_silkRibbonDance.wav"
    audio_actions = {}
    for action_id, action in manifest["actions"].items():
        loaded = catalog.definition(action_id)
        if "audio" not in action:
            assert loaded.audio_path is None
            continue
        path = root / action["audio"]
        assert loaded.audio_path == path
        assert not loaded.audio_loop
        spec = catalog.spec(action_id)
        assert spec.loops is not None
        duration_ms = spec.cycle_ms * spec.loops + spec.hold_ms
        with wave.open(str(path), "rb") as audio:
            assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (2, 2, 48000)
            assert audio.getnframes() * 1000 == duration_ms * audio.getframerate()
            assert len(audio.readframes(audio.getnframes())) == audio.getnframes() * 4
            if action_id == "silkRibbonDance":
                assert audio.getnframes() == 268_800
        audio_actions.setdefault(path.name, set()).add(action_id)

    burst_pairs = {
        f"audio_{form['burstRightAction']}.wav": {form["burstLeftAction"], form["burstRightAction"]}
        for form in manifest["forms"].values()
    }
    assert {name: actions for name, actions in audio_actions.items() if len(actions) > 1} == burst_pairs
    for form in manifest["forms"].values():
        left = catalog.definition(form["burstLeftAction"])
        right = catalog.definition(form["burstRightAction"])
        assert left.mirror_of == form["burstRightAction"]
        assert left.audio_path == right.audio_path

    assert len(audio_actions) == 28
    hashes = "".join(
        f"{name}\t{sha256((root / name).read_bytes()).hexdigest()}\n"
        for name in sorted(audio_actions)
    )
    assert sha256(hashes.encode("ascii")).hexdigest() == (
        "39d9b3dcf7be3a018fe29c03d971c48f934afc7fcf56c317fe52b45471e496b1"
    )
    assert catalog.has_voice
    assert {path.name for path in root.iterdir()} == {
        "pet.json", *(atlas["path"] for atlas in manifest["atlases"].values()), *audio_actions,
        *(path.name for path in catalog.voice_pack.files),
    }


@pytest.mark.historical_assets
def test_ziling_v2_legacy_resource_is_archived_byte_for_byte():
    root = Path(__file__).resolve().parents[1]
    restored = os.environ.get("ZILING_V2_LEGACY_ARCHIVE")
    archive = Path(restored) if restored else root / "tools/archives/ziling-v2-legacy-20260813"
    if not restored and not archive.exists():
        pytest.skip("historical ziling v2 production checkout is unavailable")
    manifest_path = archive / "pet.json"
    atlas_path = archive / "spritesheet.webp"

    assert manifest_path.is_file()
    assert atlas_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["id"] == "ziling"
    assert manifest["spriteVersionNumber"] == 2
    assert atlas_path.stat().st_size == 2_511_798
    assert sha256(atlas_path.read_bytes()).hexdigest() == (
        "3272a35d481bde46c49205c63fbfaf06883d28c5c03bd3168d5a0eb07b403540"
    )


def test_packaged_nangongwan_resource_preserves_actions_and_resident_boundaries():
    root = "pets/nangongwan"
    manifest = json.loads(resource_path(f"{root}/pet.json").read_text(encoding="utf-8"))

    assert manifest["id"] == "nangongwan"
    assert manifest["displayName"] == "南宫婉Q版"
    assert manifest["spriteVersionNumber"] == 4
    assert manifest["atlases"]["character"]["path"] == "spritesheet.webp"
    assert len(manifest["actions"]) == 32
    assert sum(spec["frameCount"] for spec in manifest["actions"].values()) == 852
    assert manifest["actions"]["idle"]["role"] == "idle"
    assert manifest["actions"]["moveRight"]["role"] == "move"
    assert manifest["actions"]["moveLeft"]["role"] == "move"
    assert manifest["actions"]["burstRight"]["role"] == "burstMove"
    assert manifest["actions"]["burstLeft"]["role"] == "burstMove"
    gaze = manifest["actions"]["gaze"]
    assert gaze["layers"][0]["row"] == 19
    assert {key: gaze[key] for key in ("label", "role", "frameCount", "frameMs", "showInMenu")} == {
        "label": "随眸相望",
        "role": "gaze",
        "frameCount": 64,
        "frameMs": 100,
        "showInMenu": False,
    }
    moonlit = manifest["actions"]["moonlitChestnut"]
    assert moonlit["layers"][0]["row"] == 23
    original = {
        "label": "月下屋檐",
        "role": "interaction",
        "frameCount": 18,
        "frameDurations": [
            90, 90, 100, 90, 100, 90, 100, 90, 110,
            110, 110, 110, 120, 120, 130, 140, 160, 220,
        ],
        "repeatCount": 1,
        "autoplayWeight": 5,
        "cooldownMs": 90000,
        "showInMenu": True,
    }
    assert {key: moonlit[key] for key in original} == original
    assert sum(moonlit["frameDurations"]) == 2080

    rooftop_chestnut = manifest["actions"]["rooftopChestnut"]
    assert rooftop_chestnut["frameCount"] == 44
    assert len(rooftop_chestnut["frameDurations"]) == 44
    assert sum(rooftop_chestnut["frameDurations"]) == 8990

    change = manifest["transformations"]["moonlitRooftop"]
    original = {
        "label": "月下屋檐",
        "enterAction": "moonlitChestnut",
        "residentActions": [
            {"action": "rooftopIdle", "weight": 18},
            {"action": "rooftopMoonGaze", "weight": 12},
            {"action": "rooftopChestnut", "weight": 20},
            {"action": "rooftopRest", "weight": 10},
            {"action": "rooftopBreeze", "weight": 10},
            {"action": "rooftopGlance", "weight": 8},
            {"action": "rooftopHair", "weight": 8},
            {"action": "rooftopBracelet", "weight": 7},
            {"action": "rooftopCranes", "weight": 7},
        ],
        "exitAction": "rooftopExit",
        "minDurationMs": 25000,
        "rampDurationMs": 20000,
        "maxDurationMs": 60000,
        "exitChanceAfterMin": 12,
        "exitChanceAfterRamp": 30,
    }

    assert {key: change[key] for key in original} == original
    assert change["avoidResidentRepeat"] and change["toForm"] == "moonlitRooftop"

    standing_cake = manifest["actions"]["tasteCake"]
    assert standing_cake["label"] == "栗糕轻尝"
    assert standing_cake["frameCount"] == 10
    assert standing_cake["autoplayWeight"] == 2
    assert standing_cake["cooldownMs"] == 35000
    assert standing_cake["showInMenu"] is True

    complete = manifest["actions"]["completeShowcase"]
    assert complete["label"] == "完整动作展示"
    assert complete["layers"][0]["row"] == 34
    assert complete["layers"][0]["startColumn"] == 0
    assert complete["frameCount"] == 448
    assert len(complete["frameDurations"]) == 448
    assert sum(complete["frameDurations"]) == 82_433
    assert (min(complete["frameDurations"]), max(complete["frameDurations"])) == (
        33,
        666,
    )
    assert complete["repeatCount"] == 1
    assert complete["autoplayWeight"] == 0
    assert complete["showInMenu"] is True
    assert complete["includeInShowcase"] is False

    atlas_path = resource_path(f"{root}/spritesheet.webp")
    atlas = QImage(str(atlas_path))
    assert not atlas.isNull()
    assert (atlas.width(), atlas.height()) == (3072, 12896)
    assert atlas.hasAlphaChannel()
    assert sha256(atlas_path.read_bytes()).hexdigest() == (
        "6c1df790c2807c6b0293cada191fbf47be644b56a77894a3feb9407f8581c728"
    )

    columns = atlas.width() // 192
    for spec in manifest["actions"].values():
        layer = spec["layers"][0]
        start = layer["row"] * columns + layer["startColumn"]
        for offset in range(spec["frameCount"]):
            row, column = divmod(start + offset, columns)
            cell = atlas.copy(column * 192, row * 208, 192, 208)
            assert alpha_count(cell) > 0

    final_rooftop = atlas.copy(5 * 192, 33 * 208, 192, 208)
    assert alpha_count(final_rooftop) > 0

    catalog = AnimationCatalog.load_pet("nangongwan")
    assert catalog.supports_gaze
    assert len(catalog.look_degrees) == 64
    assert len(
        {
            catalog.look_frame(degrees).image.constBits().tobytes()
            for degrees in catalog.look_degrees
        }
    ) == 64
    assert (catalog.look_frame(0.0).row, catalog.look_frame(0.0).column) == (19, 0)
    assert (catalog.look_frame(337.5).row, catalog.look_frame(337.5).column) == (
        22,
        12,
    )
    assert (catalog.look_frame(354.375).row, catalog.look_frame(354.375).column) == (
        22,
        15,
    )


@pytest.mark.parametrize(
    ("filename", "size", "expected_hash"),
    [
        ("spritesheet-moonlit-chestnut-v2.4.1-legacy.webp", 8_634_008,
         "990d1ee9db3632102e9f07984301519606a9cc3591585e8ef892d0ba975a9d3e"),
        ("spritesheet-moonlit-rooftop-v1.webp", 8_930_878,
         "ea6e5ab1fe9bf28aa019dc604d983ed6285ba5ae60f411e0f3a5d56c15c279e3"),
    ],
)
def test_nangongwan_legacy_moonlit_atlas_is_preserved_byte_for_byte(filename, size, expected_hash):
    root = resource_path("pets/nangongwan/pet.json").parent
    manifest = json.loads((root / "pet.json").read_text(encoding="utf-8"))
    legacy = root / filename

    assert manifest["atlases"]["character"]["path"] == "spritesheet.webp"
    assert legacy.is_file()
    payload = legacy.read_bytes()
    assert len(payload) == size
    assert sha256(payload).hexdigest() == expected_hash


def test_nangongwan_v246_active_atlas_is_archived_outside_packaged_resources():
    root = Path(__file__).resolve().parents[1]
    archive = (
        root
        / "tools"
        / "archives"
        / "nangongwan-complete-showcase-v2.4.6"
    )
    atlas = archive / "spritesheet.webp"
    manifest = archive / "pet.json"

    assert atlas.is_file()
    assert manifest.is_file()
    payload = atlas.read_bytes()
    assert len(payload) == 9_838_046
    assert sha256(payload).hexdigest() == (
        "564793e6c2e090d8e882cc4a829ceccb9bde2ab98b54b9f6126c65cf41fac77e"
    )
    assert json.loads(manifest.read_text(encoding="utf-8"))["actions"].get(
        "completeShowcase"
    ) is None
