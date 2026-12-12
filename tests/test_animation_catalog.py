from contextlib import contextmanager
from dataclasses import replace
from shutil import copyfile
from pathlib import Path

import pytest
from PySide6.QtCore import QFile, QPoint, QRect, QSize
from PySide6.QtGui import QColor, QImage

from shiyi_desktop_pet import _animation_atlas
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.animation_player import AnimationTimeline
from shiyi_desktop_pet.models import (
    ActionId,
    ActionRole,
    AnimationSpec,
    FrameAsset,
    PetActionDefinition,
    PetActionLayerDefinition,
    PetAtlasDefinition,
    PetFormDefinition,
    RenderedFrame,
)
from shiyi_desktop_pet.pet_registry import PetDefinition, PetRegistry
from shiyi_desktop_pet.resource_locator import resource_root
from pack_support import dynamic_atlas, dynamic_manifest, write_manifest


def _dynamic_catalog(tmp_path, *, manifest=None, atlas=None):
    manifest = manifest or dynamic_manifest()
    directory = write_manifest(tmp_path, manifest)
    image = atlas if atlas is not None else dynamic_atlas()
    assert image.save(str(directory / "spritesheet.webp"), "WEBP")
    definition = PetRegistry._load_definition(directory, is_bundled=False)
    return AnimationCatalog.load_definition(definition)


def _supply_cells(catalog, **images):
    catalog._atlas_dimensions.update({
        key: (image.width(), image.height()) for key, image in images.items()
    })

    class FixtureAtlasCache:
        def can_keep(self, keys):
            return True

        def cell(self, key, row, column):
            return _animation_atlas._cell(images[key], catalog._atlas_definitions[key], row, column)

    catalog._atlas_cache = FixtureAtlasCache()


def test_atlas_decode_normalizes_native_image_to_premultiplied_argb_in_place(monkeypatch):
    image = QImage(1, 1, QImage.Format.Format_ARGB32)
    color = QColor(30, 60, 90, 128)
    image.fill(color)
    atlas = PetAtlasDefinition("atlas", Path("atlas.webp"), 1, 1)

    class NativeReader:
        def size(self):
            return image.size()

        def read(self):
            return image

    @contextmanager
    def open_reader(path, label):
        yield NativeReader(), 0

    monkeypatch.setattr(_animation_atlas, "_open_webp_path_reader", open_reader)
    assert _animation_atlas._decode_atlas_image(atlas, (1, 1)) is image
    assert image.format() is QImage.Format.Format_ARGB32_Premultiplied
    assert image.pixelColor(0, 0).getRgb() == color.getRgb()


def test_atlas_header_and_decode_use_the_same_open_file(tmp_path, monkeypatch):
    path = tmp_path / "atlas.webp"
    expected = QImage(2, 1, QImage.Format.Format_RGBA8888)
    expected.fill(QColor(30, 60, 90, 128))
    assert expected.save(str(path), "WEBP")
    original_open = Path.open
    opened_files = []
    reader_handles = []

    def track_open(candidate, *args, **kwargs):
        stream = original_open(candidate, *args, **kwargs)
        if candidate == path:
            opened_files.append((stream, stream.fileno()))
        return stream

    class RecordingFile(QFile):
        def open(self, handle, *args):
            reader_handles.append(handle)
            return super().open(handle, *args)

    monkeypatch.setattr(Path, "open", track_open)
    monkeypatch.setattr(_animation_atlas, "QFile", RecordingFile)
    atlas = PetAtlasDefinition("atlas", path, 1, 1)
    image = _animation_atlas._decode_atlas_image(atlas, (2, 1))

    assert image.size() == expected.size()
    assert image.pixelColor(0, 0).alpha() == 128
    [(stream, handle)] = opened_files
    assert reader_handles == [handle]
    assert stream.closed


@pytest.fixture
def synthetic_catalog(monkeypatch) -> AnimationCatalog:
    body = QImage(192, 208, QImage.Format.Format_ARGB32_Premultiplied)
    body.fill(QColor(255, 255, 255, 255))
    effects = QImage(768, 416, QImage.Format.Format_ARGB32_Premultiplied)
    effects.fill(QColor(0, 0, 0, 0))
    effects.setPixelColor(383, 415, QColor(0, 0, 255, 255))
    effects.setPixelColor(384 + 5, 5, QColor(255, 0, 0, 255))

    action = PetActionDefinition(
        "spell",
        "spell",
        "Spell",
        0,
        spec=AnimationSpec(0, 1, 100, 1),
        layers=(
            PetActionLayerDefinition(
                "effects", 0, 0, 192, 400
            ),
            PetActionLayerDefinition(
                "character", 0, 0, 96, 200, hit_test=True
            ),
            PetActionLayerDefinition(
                "effects",
                0,
                1,
                192,
                400,
                optional_in_simplified=True,
            ),
        ),
    )
    atlases = (
        PetAtlasDefinition("character", Path("character.webp"), 192, 208),
        PetAtlasDefinition("effects", Path("effects.webp"), 384, 416),
    )
    forms = (
        PetFormDefinition(
            "human",
            "Human",
            "spell",
            "spell",
            "spell",
            "spell",
            "spell",
            ("spell",),
        ),
        PetFormDefinition(
            "whiteFox",
            "White fox",
            "spell",
            "spell",
            "spell",
            None,
            "spell",
            ("spell",),
        ),
    )
    images = {"character": body, "effects": effects}
    dimensions = {key: (image.width(), image.height()) for key, image in images.items()}
    body_cells = {"character": {(0, 0)}, "effects": set()}

    def decode_atlas(atlas, expected_dimensions):
        assert expected_dimensions == dimensions[atlas.key]
        return images[atlas.key]

    monkeypatch.setattr(_animation_atlas, "_decode_atlas_image", decode_atlas)
    definition = PetDefinition(
        pet_id="synthetic-v4",
        display_name="Synthetic pet",
        description="",
        manifest_path=Path("pet.json"),
        is_bundled=False,
        icon_frame=(0, 0),
        actions=(action,),
        atlases=atlases,
        forms=forms,
        default_form="human",
    )
    return AnimationCatalog.load_definition(definition, inspected_atlases=(dimensions, body_cells))


def _minimal_definition(
    tmp_path: Path, atlases: tuple[PetAtlasDefinition, ...]
) -> PetDefinition:
    action = PetActionDefinition(
        "idle",
        "idle",
        "Idle",
        0,
        spec=AnimationSpec(0, 1, 100, None),
        role=ActionRole.IDLE,
        layers=(
            PetActionLayerDefinition(
                atlases[0].key, 0, 0, 0, 0, hit_test=True
            ),
        ),
    )
    form = PetFormDefinition(
        "human", "Human", "idle", "idle", "idle", None, "idle", ("idle",)
    )
    return PetDefinition(
        pet_id="syntheticPet",
        display_name="Synthetic pet",
        description="",
        manifest_path=tmp_path / "pet.json",
        is_bundled=False,
        icon_frame=(0, 0),
        actions=(action,),
        atlases=atlases,
        forms=(form,),
        default_form="human",
    )


def _mapped_two_frame_definition(
    tmp_path: Path, frame_map: tuple[int | None, ...]
) -> PetDefinition:
    atlas_path = tmp_path / "mapped.webp"
    image = QImage(4, 1, QImage.Format.Format_RGBA8888)
    image.fill(QColor(255, 255, 255, 255))
    image.setPixelColor(0, 0, QColor(255, 255, 255, 254))
    assert image.save(str(atlas_path), "WEBP")
    definition = _minimal_definition(
        tmp_path,
        (PetAtlasDefinition("mapped", atlas_path, 1, 1),),
    )
    action = definition.actions[0]
    return replace(
        definition,
        actions=(
            replace(
                action,
                spec=AnimationSpec(0, 2, 100, None),
                layers=(replace(action.layers[0], frame_map=frame_map),),
            ),
        ),
    )


def test_catalog_composes_layers_around_one_anchor_and_keeps_body_hit_area(synthetic_catalog):
    catalog = synthetic_catalog
    full = catalog.rendered_frames("spell", "full")[0]
    simple = catalog.rendered_frames("spell", "simplified")[0]

    assert full.image.size() == QSize(384, 416)
    assert simple.identity != full.identity
    assert full.body_rect == QRect(96, 200, 192, 208)
    assert full.anchor == QPoint(192, 400)
    assert full.body_image.size() == QSize(192, 208)
    assert full.image.pixelColor(5, 5).alpha() > 0
    assert simple.image.pixelColor(5, 5).alpha() == 0


def test_rendering_resolves_frame_maps_caches_and_drops_only_optional_layers(synthetic_catalog):
    catalog = synthetic_catalog
    action = catalog._action_map["spell"]
    layers = tuple(
        replace(
            layer,
            frame_map=(0, 0, 0)
            if layer.atlas_id == "character" or not layer.optional_in_simplified
            else (0, None, 0),
        )
        for layer in action.layers
    )
    catalog._action_map["spell"] = replace(
        action, spec=AnimationSpec(0, 3, 100, 1), layers=layers
    )

    full = catalog.rendered_frames("spell", "full")
    simplified = catalog.rendered_frames("spell", "simplified")

    assert catalog.rendered_frames("spell", "full") is full
    assert catalog.rendered_frames("spell", "simplified") is simplified
    assert len(full) == 3
    assert full[0].image.pixelColor(5, 5).alpha() > 0
    assert full[1].image.pixelColor(5, 5).alpha() == 0
    assert full[2].image.pixelColor(5, 5).alpha() > 0
    assert simplified[0].image.pixelColor(5, 5).alpha() == 0
    assert simplified[0].image.pixelColor(383, 415).alpha() > 0
    assert simplified[0].body_image.pixelColor(0, 0).alpha() > 0


def test_rendering_mirrors_layer_pixels_and_body_alpha_together(synthetic_catalog):
    catalog = synthetic_catalog
    body = QImage(192, 208, QImage.Format.Format_RGBA8888)
    body.fill(QColor(0, 0, 0, 0))
    body.setPixelColor(0, 50, QColor(255, 255, 255, 255))
    _supply_cells(catalog, character=body)
    source = catalog._action_map["spell"]
    body_layer = next(layer for layer in source.layers if layer.hit_test)
    catalog._action_map["mirrored"] = replace(
        source,
        key="mirrored",
        action_id="mirrored",
        mirror_of="source",
        layers=(body_layer,),
    )

    frame = catalog.rendered_frames("mirrored")[0]

    assert frame.image.pixelColor(191, 50).alpha() == 255
    assert frame.image.pixelColor(0, 50).alpha() == 0
    assert frame.body_image.pixelColor(191, 50).alpha() == 255


def test_rendering_mirrors_asymmetric_world_geometry_as_one_transform(synthetic_catalog):
    catalog = synthetic_catalog
    body = QImage(4, 2, QImage.Format.Format_RGBA8888)
    body.fill(QColor(0, 0, 0, 0))
    body.setPixelColor(0, 0, QColor(255, 0, 0, 255))
    effect = QImage(2, 2, QImage.Format.Format_RGBA8888)
    effect.fill(QColor(0, 0, 0, 0))
    effect.setPixelColor(0, 0, QColor(0, 0, 255, 255))
    catalog._atlas_definitions = {
        "body": PetAtlasDefinition("body", Path("body.webp"), 4, 2),
        "effect": PetAtlasDefinition("effect", Path("effect.webp"), 2, 2),
    }
    _supply_cells(catalog, body=body, effect=effect)
    catalog._action_map["mirrored"] = PetActionDefinition(
        "mirrored",
        "mirrored",
        "Mirrored",
        0,
        spec=AnimationSpec(0, 1, 100, 1),
        mirror_of="source",
        layers=(
            PetActionLayerDefinition("body", 0, 0, 1, 1, hit_test=True),
            PetActionLayerDefinition(
                "effect", 0, 0, 0, 0, offset_x=4, offset_y=-1
            ),
        ),
    )

    frame = catalog.rendered_frames("mirrored")[0]

    assert frame.image.size() == QSize(7, 2)
    assert frame.image.pixelColor(6, 0) == QColor(255, 0, 0, 255)
    assert frame.image.pixelColor(1, 0) == QColor(0, 0, 255, 255)
    assert frame.image.pixelColor(0, 0).alpha() == 0
    assert frame.body_image.pixelColor(3, 0) == QColor(255, 0, 0, 255)
    assert frame.body_rect == QRect(3, 0, 4, 2)
    assert frame.anchor == QPoint(6, 1)


def test_catalog_loads_real_multi_atlas_webps_over_fifty_million_pixels(tmp_path):
    first_path = tmp_path / "first.webp"
    second_path = tmp_path / "second.webp"
    size = (5_001, 5_000)
    image = QImage(*size, QImage.Format.Format_RGBA8888)
    image.fill(QColor(0, 0, 0, 0))
    image.setPixelColor(0, 0, QColor(255, 0, 0, 255))
    assert image.save(str(first_path), "WEBP")
    del image
    copyfile(first_path, second_path)
    atlases = (
        PetAtlasDefinition("first", first_path, 1, 1),
        PetAtlasDefinition("second", second_path, 1, 1),
    )
    definition = replace(_minimal_definition(tmp_path, atlases), icon_atlas="second")

    catalog = AnimationCatalog.load_definition(definition)

    assert catalog._atlas_dimensions == {"first": size, "second": size}
    assert catalog.rendered_frames("idle")[0].image.pixelColor(0, 0).alpha() == 255
    assert catalog.icon_image().pixelColor(0, 0).alpha() == 255


def test_catalog_accepts_two_action_frames_mapped_to_local_cells_two_and_three(
    tmp_path: Path,
):
    definition = _mapped_two_frame_definition(tmp_path, (2, 3))

    catalog = AnimationCatalog.load_definition(definition)

    assert len(catalog.rendered_frames("idle")) == 2
    assert {frame.column for frame in catalog.frames("idle")} == {2, 3}


def test_catalog_preserves_gaze_anchor_ratio(tmp_path: Path):
    definition = replace(
        _mapped_two_frame_definition(tmp_path, (0, 1)),
        gaze_anchor_ratio=(0.25, 0.75),
    )

    catalog = AnimationCatalog.load_definition(definition)

    assert catalog.gaze_anchor_ratio == (0.25, 0.75)


def test_catalog_rejects_mapped_local_cell_outside_decoded_atlas(
    tmp_path: Path,
):
    definition = _mapped_two_frame_definition(tmp_path, (2, 4))

    with pytest.raises(ValueError, match="unavailable mapped atlas cell"):
        AnimationCatalog.load_definition(definition)


def test_default_form_uses_catalog_rendering_and_reports_its_capabilities(tmp_path):
    cat = AnimationCatalog.load_default()
    dynamic = _dynamic_catalog(tmp_path)
    for catalog in (cat, dynamic):
        assert catalog.default_form == "default" and catalog.form_keys == ("default",)
        assert catalog.base_body_size("default") == (192, 208)
        assert catalog.idle_action_for("default") == catalog.idle_action
        assert catalog.supports_gaze_for("default") == catalog.supports_gaze
        assert catalog.movement_actions_for("default", 1) == catalog.movement_actions(1)
        assert catalog.interaction_actions_for("default") == catalog.interaction_actions()
        assert catalog.representative_action_for("default") == catalog.idle_action
        with pytest.raises(ValueError, match="unknown form"):
            catalog.idle_action_for("missing")
    gaze = cat.look_frame_for("default", 0.0)
    assert isinstance(gaze, RenderedFrame)
    assert gaze.body_image == cat.look_frame(0).image
    with pytest.raises(ValueError, match="supported gaze step"):
        dynamic.look_frame_for("default", 0.0)


def test_wrapped_frames_and_mirrored_pixels(tmp_path):
    manifest = dynamic_manifest()
    atlas = dynamic_atlas()
    atlas.setPixelColor(7*192 + 5, 2*208 + 5, QColor(255, 255, 255, 255))
    for key in ("walkRight", "walkLeft"):
        action = manifest["actions"][key]
        action["layers"][0].update(row=2, startColumn=7)
        action.update(frameCount=2, frameDurations=[80, 90])
    catalog = _dynamic_catalog(tmp_path, manifest=manifest, atlas=atlas)
    assert [(f.row, f.column) for f in catalog.frames("walkRight")] == [(2, 7), (3, 0)]
    assert catalog.rendered_frames("walkRight")[0].image.pixelColor(5, 5).alpha() == 255
    assert catalog.rendered_frames("walkLeft")[0].image.pixelColor(186, 5).alpha() == 255
    assert catalog.look_degrees == ()


def test_non_default_form_exposes_no_gaze_frames(synthetic_catalog):
    catalog = synthetic_catalog

    assert catalog.form_keys == ("human", "whiteFox")
    assert catalog.supports_gaze_for("human")
    assert not catalog.supports_gaze_for("whiteFox")
    assert isinstance(catalog.look_frame_for("human", 0.0), RenderedFrame)
    with pytest.raises(ValueError, match="supported gaze step"):
        catalog.look_frame_for("whiteFox", 0.0)


def test_base_body_size_uses_scaled_form_idle_without_rendering(synthetic_catalog):
    catalog = synthetic_catalog
    idle = catalog.definition("spell")
    body = next(layer for layer in idle.layers if layer.hit_test)
    catalog._action_map["foxIdle"] = replace(
        idle, layers=(replace(body, scale_percent=75),)
    )
    catalog._form_map["whiteFox"] = replace(
        catalog._form_map["whiteFox"], idle_action="foxIdle"
    )

    assert catalog.base_body_size("human") == (192, 208)
    assert catalog.base_body_size("whiteFox") == (144, 156)
    assert catalog._rendered_actions == {}


def test_catalog_exposes_all_actions_and_look_directions():
    catalog = AnimationCatalog.load_default()
    expected = {
        ActionId.IDLE: 7,
        ActionId.RUN_RIGHT: 8,
        ActionId.RUN_LEFT: 8,
        ActionId.WAVE: 4,
        ActionId.JUMP: 5,
        ActionId.BELLY_FLOP: 8,
        ActionId.EXPECT: 6,
        ActionId.PATROL: 6,
        ActionId.CURIOUS: 6,
    }
    assert {action: len(catalog.frames(action)) for action in expected} == expected


def test_catalog_exposes_pet_specific_menu_names_and_safe_autoplay_pool():
    shiyi = AnimationCatalog.load_pet("shiyi")
    ziling = AnimationCatalog.load_pet("ziling")

    assert dict(shiyi.action_menu_items())["抬爪招呼"] == ActionId.WAVE
    menu = dict(ziling.action_menu_items())
    assert menu["拱手稽首"] == "salute"
    assert menu["凝眸远望"] == "whiteWatch"
    assert menu["广寒抚筝"] == "zhengPhrase"
    assert menu["素手奉茶"] == "serveTea"
    assert menu["惊鸿袖舞"] == "silkRibbonDance"
    assert "随眸相望" not in menu
    assert "撒娇翻肚" not in menu
    autoplay = dict(ziling.autoplay_actions())
    assert autoplay == {
        "salute": 18, "veilTouch": 18, "pipaCast": 22, "bellAndOrbs": 20, "dualOrbs": 18,
        "whiteWatch": 22, "pendantGlow": 28,
        "farewellLook": 20, "zhengPhrase": 30, "passVial": 22,
        "serveTea": 28, "tiannanSmile": 22,
        "silkRibbonDance": 26, "ankletStep": 24, "waistSway": 22, "charmWink": 24,
        "lotusTiptoe": 24,
    }
    assert ziling.showcase_actions() == ("salute", "veilTouch", "pipaCast", "bellAndOrbs", "dualOrbs")
    assert {action for form in ziling.forms for action in ziling.showcase_actions(form.key)} == autoplay.keys()
    for transformation in ziling.transformations:
        assert transformation.enter_action not in menu.values()
        assert transformation.exit_action not in menu.values()
    assert not ziling.supports_gaze
    assert not ziling.look_degrees
    assert tuple(shiyi.look_degrees) == tuple(index * 22.5 for index in range(16))
    assert all(not shiyi.look_frame(degrees).image.isNull() for degrees in shiyi.look_degrees)


def test_catalog_builds_precise_action_help_and_current_digit_mapping():
    catalog = AnimationCatalog.load_pet("nangongwan")
    details = catalog.action_menu_details()

    burst = details["burstRight"]
    assert "10 帧" in burst
    assert "90–160 毫秒" in burst
    assert "总时长约 1.2 秒" in burst
    assert "第 4–8 帧" in burst
    assert "50%" in burst
    assert "至少 280 像素" in burst
    assert "1/20" in burst
    assert "45 秒" in burst

    spell = details["reincarnationLight"]
    assert "180 秒" in spell
    assert "spell" in spell
    assert "慢速时长乘 1.25" in spell

    shortcuts = dict(catalog.digit_shortcut_labels())
    assert shortcuts[1] == "静立凝神"
    assert shortcuts[2] == "御风向右"
    assert shortcuts[4] == "遗帕相赠"
    assert shortcuts[0] == "按权重随机"


def test_effective_slots_preserve_declared_duplicates_and_independent_actions(tmp_path):
    manifest = dynamic_manifest()
    original = manifest["actions"]["manualShowcase"]
    for action in ("altOnly", "independent", "random"):
        manifest["actions"][action] = dict(original)
    manifest["forms"]["default"]["interactionActions"].append("random")
    manifest["digitShortcuts"] = {"4": "altOnly", "5": "hello", "6": "hello", "7": "independent"}
    base = _dynamic_catalog(tmp_path, manifest=manifest)._definition
    alternative = PetFormDefinition(
        "alternative", "Alternative", "rest", None, None, None, "altOnly", ("hello", "altOnly"),
    )
    catalog = AnimationCatalog.load_definition(replace(base, forms=(*base.forms, alternative)))

    default = catalog.effective_digit_shortcuts("default")
    assert default == {
        0: ActionId.RANDOM, 1: "rest", 2: "walkRight", 3: "walkLeft",
        5: "hello", 6: "hello", 7: "independent", 8: "manualShowcase", 9: "random",
    }
    assert default[0] is ActionId.RANDOM and default[9] is not ActionId.RANDOM
    assert catalog.hotkey_action(4) == "altOnly"
    assert catalog.effective_digit_shortcuts("alternative") == {
        0: ActionId.RANDOM, 1: "rest", 4: "altOnly", 5: "hello", 6: "hello", 7: "independent",
    }
    assert catalog.double_click_action("alternative") == "altOnly"


def test_a_form_with_only_a_looping_interaction_has_no_fixed_interaction_shortcuts(tmp_path):
    base = _dynamic_catalog(tmp_path)._definition
    existing = next(action for action in base.actions if action.action_id == "hello")
    looping = replace(existing, key="looping", action_id="looping", spec=replace(existing.spec, loops=None))
    still = PetFormDefinition("still", "Still", "rest", None, None, None, "looping", ("looping",))
    catalog = AnimationCatalog.load_definition(replace(
        base, forms=(*base.forms, still), actions=(*base.actions, looping),
    ))
    assert catalog.effective_digit_shortcuts("still") == {0: ActionId.RANDOM, 1: "rest"}
    assert catalog.chat_actions_for("still") == ()
    assert catalog.double_click_action("still") is None


def test_nangongwan_exposes_persistent_rooftop_state_and_standing_cake_action():
    catalog = AnimationCatalog.load_pet("nangongwan")
    menu = dict(catalog.action_menu_items())
    autoplay = dict(catalog.autoplay_actions())

    assert menu["月下屋檐"] == "moonlitChestnut"
    assert menu["栗糕轻尝"] == "tasteCake"
    assert autoplay["moonlitChestnut"] == 5
    assert autoplay["tasteCake"] == 2
    assert "moonlitChestnut" not in catalog.showcase_actions()
    assert "tasteCake" in catalog.showcase_actions()
    assert len(catalog.frames("tasteCake")) == 10
    assert menu["完整动作展示"] == "completeShowcase"
    assert "completeShowcase" not in autoplay
    assert "completeShowcase" not in catalog.showcase_actions()
    assert len(catalog.frames("completeShowcase")) == 448
    assert catalog.spec("completeShowcase").cycle_ms == 82_433
    assert autoplay["moonlitChestnut"] / sum(autoplay.values()) == pytest.approx(
        5 / 103
    )
    state = catalog.transformation_for_enter_action("moonlitChestnut")
    assert state.key == "moonlitRooftop"
    assert state.label == "月下屋檐"
    assert state.exit_action == "rooftopExit"
    assert [(choice.action_id, choice.weight) for choice in state.resident_actions] == [
        ("rooftopIdle", 18),
        ("rooftopMoonGaze", 12),
        ("rooftopChestnut", 20),
        ("rooftopRest", 10),
        ("rooftopBreeze", 10),
        ("rooftopGlance", 8),
        ("rooftopHair", 8),
        ("rooftopBracelet", 7),
        ("rooftopCranes", 7),
    ]


def test_moonlit_rooftop_clips_share_exact_resident_boundaries():
    catalog = AnimationCatalog.load_pet("nangongwan")
    action = "moonlitChestnut"
    spec = catalog.spec(action)
    frames = catalog.frames(action)

    assert [(frame.row, frame.column) for frame in frames] == [
        divmod(23 * 16 + offset, 16) for offset in range(18)
    ]
    assert spec.cycle_ms == 2080
    assert spec.loops == 1

    boundary = frames[-1].image.constBits().tobytes()
    for resident_action in (
        "rooftopIdle",
        "rooftopMoonGaze",
        "rooftopChestnut",
        "rooftopRest",
        "rooftopBreeze",
        "rooftopGlance",
        "rooftopHair",
        "rooftopBracelet",
        "rooftopCranes",
    ):
        resident = catalog.frames(resident_action)
        assert resident[0].image.constBits().tobytes() == boundary
        assert resident[-1].image.constBits().tobytes() == boundary
    chestnut_frames = catalog.frames("rooftopChestnut")
    assert len(chestnut_frames) == 44
    chestnut_poses = set()
    for frame in chestnut_frames:
        pose = frame.image.copy(0, 133, 192, 75)
        chestnut_poses.add(pose.constBits().tobytes())
    assert len(chestnut_poses) >= 4
    assert catalog.frames("rooftopExit")[0].image.constBits().tobytes() == boundary

    timeline = AnimationTimeline()
    timeline.start(action, 0)
    assert timeline.advance(2079, spec).frame_index == 17
    assert not timeline.advance(2079, spec).finished
    assert timeline.advance(2080, spec).frame_index == 17
    assert timeline.advance(2080, spec).finished


def test_catalog_loads_each_bundled_pet_and_rejects_unknown_id():
    shiyi = AnimationCatalog.load_pet("shiyi")
    ziling = AnimationCatalog.load_pet("ziling")

    assert shiyi.pet_id == "shiyi"
    assert shiyi.display_name == "十一"
    assert ziling.pet_id == "ziling"
    assert ziling.display_name == "紫灵"
    assert shiyi.frames(ActionId.IDLE)[0].image != ziling.frames(ActionId.IDLE)[0].image

    with pytest.raises(ValueError, match="unknown pet"):
        AnimationCatalog.load_pet("missing")


def test_catalog_exposes_configured_visible_icon_frame():
    pet = PetRegistry._load_definition(resource_root() / "pets/shiyi", is_bundled=True)
    catalog = AnimationCatalog.load_definition(replace(pet, icon_frame=(3, 1)))

    icon_image = catalog.icon_image()

    assert icon_image == catalog.frames(ActionId.WAVE)[1].image
    assert catalog.icon_frame == (3, 1)


@pytest.mark.parametrize("icon_frame", [(-1, 0), (11, 0), (0, 8), (0, 7)])
def test_catalog_rejects_invalid_or_empty_icon_frame(icon_frame):
    with pytest.raises(ValueError, match="iconFrame"):
        pet = PetRegistry._load_definition(resource_root() / "pets/shiyi", is_bundled=True)
        AnimationCatalog.load_definition(replace(pet, icon_frame=icon_frame))


def test_alpha_hit_test_uses_scaled_visible_pixel():
    catalog = AnimationCatalog.load_default()
    frame = catalog.frames(ActionId.IDLE)[0]
    assert catalog.hit_test(frame, 96, 150, 1.0)
    assert not catalog.hit_test(frame, 0, 0, 1.0)
    assert catalog.hit_test(frame, 192, 300, 2.0)


def test_alpha_hit_test_rejects_negative_fractional_window_coordinates():
    image = QImage(192, 208, QImage.Format.Format_RGBA8888)
    image.fill(QColor(0, 0, 0, 0))
    image.setPixelColor(0, 0, QColor(255, 255, 255, 255))
    frame = FrameAsset(image, 0, 0)
    catalog = AnimationCatalog.__new__(AnimationCatalog)

    assert not catalog.hit_test(frame, -0.1, 0, 1.0)
    assert not catalog.hit_test(frame, 0, -0.1, 1.0)


@pytest.mark.parametrize(("case", "message"), [
    ("invalid", "decode"), ("dimensions", "multiple"), ("no_alpha", "alpha"),
    ("empty_body", "empty"),
])
def test_decoded_atlas_and_referenced_body_validation(tmp_path, case, message):
    manifest = dynamic_manifest()
    directory = write_manifest(tmp_path, manifest)
    path = directory / "spritesheet.webp"
    if case == "dimensions":
        image = QImage(1535, 832, QImage.Format.Format_RGBA8888)
        image.fill(QColor(0, 0, 0, 0))
    elif case == "no_alpha":
        image = QImage(1536, 832, QImage.Format.Format_RGB888)
        image.fill(QColor(12, 34, 56))
    elif case == "empty_body":
        image = dynamic_atlas()
        image.setPixelColor(192 + 5, 5, QColor(0, 0, 0, 0))
    if case != "invalid":
        assert image.save(str(path), "WEBP")
    definition = PetRegistry._load_definition(directory, is_bundled=False)
    with pytest.raises(ValueError, match=message):
        AnimationCatalog.load_definition(definition)


def test_alpha_hit_test_rejects_invalid_scale_and_upper_bounds():
    image = QImage(192, 208, QImage.Format.Format_RGBA8888)
    image.fill(QColor(255, 255, 255, 255))
    frame = FrameAsset(image, 0, 0)
    catalog = AnimationCatalog.__new__(AnimationCatalog)

    assert not catalog.hit_test(frame, 0, 0, 0)
    assert not catalog.hit_test(frame, 0, 0, -1)
    assert not catalog.hit_test(frame, 192, 0, 1.0)
    assert not catalog.hit_test(frame, 0, 208, 1.0)


def test_unknown_direction_is_rejected():
    with pytest.raises(ValueError, match="supported gaze step"):
        AnimationCatalog.load_default().look_frame(13.0)


def test_nearest_gaze_accepts_continuous_angles_and_wraps_at_zero():
    catalog = AnimationCatalog.load_default()

    exact = catalog.nearest_look_frame(22.5)
    below_boundary = catalog.nearest_look_frame(11.2)
    above_boundary = catalog.nearest_look_frame(11.3)
    wrapped = catalog.nearest_look_frame(358.7)

    assert exact == catalog.look_frame(22.5)
    assert below_boundary == catalog.look_frame(0.0)
    assert above_boundary == catalog.look_frame(22.5)
    assert wrapped == catalog.look_frame(0.0)

    with pytest.raises(ValueError, match="between 0 and 360"):
        catalog.nearest_look_frame(360.0)


def test_sixty_four_direction_gaze_uses_fine_runtime_steps_and_compact_manual_menu():
    catalog = AnimationCatalog.load_pet("nangongwan")

    assert len(catalog.look_degrees) == 64
    assert catalog.look_degrees[:3] == (0.0, 5.625, 11.25)
    assert len(catalog.manual_look_degrees) == 16
    assert catalog.manual_look_degrees[:3] == (0.0, 22.5, 45.0)
    assert catalog.nearest_look_frame(2.8) == catalog.look_frame(0.0)
    assert catalog.nearest_look_frame(2.9) == catalog.look_frame(5.625)
    assert catalog.nearest_look_frame(357.5) == catalog.look_frame(0.0)


def test_catalog_supports_dynamic_frame_counts_roles_and_mirrored_actions(tmp_path):
    catalog = _dynamic_catalog(tmp_path)
    assert catalog.idle_action == "rest"
    assert len(catalog.frames("rest")) == 3
    assert len(catalog.frames("walkRight")) == 5
    assert len(catalog.frames("dashRight")) == 8
    assert catalog.spec("walkRight").frame_ms == 80
    assert catalog.definition("dashRight").role is ActionRole.BURST_MOVE
    assert [item.action_id for item in catalog.movement_actions(1)] == [
        "walkRight",
        "dashRight",
    ]
    assert catalog.interaction_actions() == ("hello", "manualShowcase")
    assert dict(catalog.action_menu_items())["完整动作展示"] == "manualShowcase"
    assert "manualShowcase" not in dict(catalog.autoplay_actions())
    assert "manualShowcase" not in catalog.showcase_actions()
    assert "不参加通用“动作展示”" in catalog.action_menu_details()["manualShowcase"]
    assert not catalog.supports_gaze
    assert catalog.look_degrees == ()
    assert catalog.frames("walkRight")[0].image.pixelColor(5, 5).alpha() == 255
    assert catalog.frames("walkLeft")[0].image.pixelColor(186, 5).alpha() == 255



def test_single_layer_shares_image_and_bounds_rendered_action_cache():
    catalog = AnimationCatalog.load_pet("songyu")

    assert catalog.atlas_size == (4144, 11842)
    assert "character" in catalog._atlas_cache._images

    idle_frames = catalog.rendered_frames("idle", "full")
    burst_left_frames = catalog.rendered_frames("burstLeft", "full")
    assert idle_frames[0].image is idle_frames[0].body_image
    assert burst_left_frames[0].image is burst_left_frames[0].body_image

    for action_id in (
        "idle",
        "moveRight",
        "moveLeft",
        "burstRight",
        "burstLeft",
        "bellIdle",
        "guzhengPlay",
    ):
        frames = catalog.rendered_frames(action_id, "full")
        assert len(frames) > 0
        assert (
            len(catalog._rendered_actions)
            <= 4
        )
    assert ("guzhengPlay", "full") in catalog._rendered_actions
    assert ("idle", "full") not in catalog._rendered_actions
    cached = catalog._rendered_actions["bellIdle", "full"]
    assert catalog.rendered_frames("bellIdle", "full") is cached
    assert next(reversed(catalog._rendered_actions)) == ("bellIdle", "full")
