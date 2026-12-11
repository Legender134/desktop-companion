"""Hit-zone pack contracts, resolution, and click voice integration."""

from dataclasses import replace
import json
from pathlib import Path
from random import Random
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator
from PySide6.QtCore import QEvent, QPointF, Qt

from app_support import _StaticPetRegistry
from pack_support import dynamic_manifest, write_fixture_atlases, write_manifest
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.async_preloader import compact_rendered_frame, scale_surface
from shiyi_desktop_pet.hit_zones import BodyHit, HitZoneActionChoice, HitZoneDefinition, HitZoneResolver, parse_hit_zones
from shiyi_desktop_pet.models import ActionId
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.pet_window import PetWindow
from shiyi_desktop_pet.voice_pack import VoiceClipSelector, load_voice_pack
from test_form_pack_upgrade import catalog_for, peer_pack
from test_multi_pet_routing import two_pets
from test_pet_window import _mirror_strip_catalog, _mouse_event
from test_voice_integration import create_app
from test_voice_system import _clip, _write_voice, voice_assets


def _rect_zone(zone_id="face", *, action="hello", **fields):
    return {"id": zone_id, "rect": [0.25, 0.25, 0.5, 0.5], "actions": [{"action": action, "weight": 1}], **fields}


def _polygon_zone(vertices):
    return {"id": "face", "polygon": vertices, "actions": [{"action": "hello", "weight": 1}]}


def _pack(tmp_path, manifest):
    directory = write_manifest(tmp_path, manifest)
    write_fixture_atlases(directory, manifest)
    return PetRegistry._load_definition(directory, is_bundled=False)


def _schema_validator(name):
    schema_path = Path(__file__).resolve().parents[1] / "schemas" / name
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


@pytest.fixture(scope="module")
def zone_pack_validator():
    return _schema_validator("pet-pack.schema.json")


@pytest.mark.parametrize("scope", ["root", "form"])
@pytest.mark.parametrize("zones", [
    pytest.param(None, id="non-array"),
    pytest.param([_rect_zone(f"zone{i}") for i in range(33)], id="too-many"),
    pytest.param([False], id="non-object"),
    pytest.param([_rect_zone("hit:face")], id="invalid-id"),
    pytest.param([_rect_zone("Face")], id="uppercase-id"),
    pytest.param([_rect_zone("face\n")], id="id-trailing-newline"),
    pytest.param([_rect_zone(extra=True)], id="unknown-field"),
    pytest.param([{"id": "face", "actions": [{"action": "hello", "weight": 1}]}], id="no-geometry"),
    pytest.param([_rect_zone(polygon=[[0, 0], [1, 0], [0, 1]])], id="two-geometries"),
    pytest.param([_rect_zone(rect=[0, 0, 1])], id="short-rect"),
    pytest.param([_rect_zone(rect=[0, 0, 1, 1, 0])], id="long-rect"),
    pytest.param([_rect_zone(rect=[0, 0, 1, 0])], id="zero-height"),
    pytest.param([_rect_zone(rect=[-0.1, 0, 1, 1])], id="outside-canvas"),
    pytest.param([_rect_zone(rect=[False, 0, 1, 1])], id="boolean-coordinate"),
    pytest.param([_polygon_zone([[0, 0], [1, 0]])], id="short-polygon"),
    pytest.param([_polygon_zone([[i / 16, 0] for i in range(17)])], id="long-polygon"),
    pytest.param([_polygon_zone([[0, 0], [1, 0], [0, 0]])], id="duplicate-vertex"),
    pytest.param([_polygon_zone([[0, 0], [1, 0], [0, 1, 0]])], id="malformed-vertex"),
    pytest.param([_polygon_zone([[0, 0], [1, 0], [0, 1.1]])], id="outside-vertex"),
    pytest.param([_rect_zone(priority=True)], id="boolean-priority"),
    pytest.param([_rect_zone(priority=1.5)], id="fractional-priority"),
    pytest.param([_rect_zone(cooldownMs=-1)], id="negative-cooldown"),
    pytest.param([_rect_zone(cooldownMs=0.5)], id="fractional-cooldown"),
    pytest.param([_rect_zone(voiceTrigger="hit:face:eye")], id="malformed-trigger"),
    pytest.param([_rect_zone(actions=[])], id="empty-actions"),
    pytest.param([_rect_zone(actions=[{"action": "hello"}])], id="missing-weight"),
    pytest.param([_rect_zone(actions=[{"action": "hello", "weight": 1, "extra": 1}])], id="unknown-action-field"),
    pytest.param([_rect_zone(actions=[{"action": "hello", "weight": False}])], id="boolean-weight"),
    pytest.param([_rect_zone(actions=[{"action": "hello", "weight": 0}])], id="zero-weight"),
    pytest.param([_rect_zone(action="hit:hello")], id="malformed-action-id"),
])
def test_hit_zone_schema_and_loader_reject_invalid_fields(tmp_path, zone_pack_validator, scope, zones):
    manifest = dynamic_manifest()
    target = manifest if scope == "root" else manifest["forms"]["default"]
    target["hitZones"] = zones

    assert not zone_pack_validator.is_valid(manifest)
    with pytest.raises(ValueError, match="hitZones"):
        _pack(tmp_path, manifest)


@pytest.mark.parametrize(("zones", "message"), [
    ([_rect_zone(), _rect_zone(priority=1)], "duplicates"),
    ([_rect_zone(rect=[0.6, 0, 0.5, 1])], "unit square"),
    ([_rect_zone(rect=[0, 0.7, 1, 0.4])], "unit square"),
    ([_polygon_zone([[0, 0], [0.5, 0.5], [1, 1]])], "signed area"),
    ([_polygon_zone([[0, 0], [0, 1], [1, 0]])], "signed area"),
    ([_polygon_zone([[0, 0], [1, 1], [0, 1], [0.75, 0]])], "self-intersect"),
    ([_polygon_zone([[1, 0], [0.5, 0], [1, 1], [0, 1], [0, 0]])], "overlapping adjacent"),
    ([_rect_zone(action="missing")], "finite interaction"),
    ([_rect_zone(action="rest")], "finite interaction"),
    ([_rect_zone(action="walkRight")], "finite interaction"),
])
def test_hit_zone_runtime_checks_geometry_and_references(tmp_path, zone_pack_validator, zones, message):
    manifest = dynamic_manifest() | {"hitZones": zones}

    zone_pack_validator.validate(manifest)
    with pytest.raises(ValueError, match=message):
        _pack(tmp_path, manifest)


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_hit_zone_rejects_nonfinite_geometry(number):
    with pytest.raises(ValueError, match="finite numbers"):
        parse_hit_zones([_rect_zone(rect=[0, 0, number, 1])], "hitZones")
    with pytest.raises(ValueError, match="finite numbers"):
        parse_hit_zones([_polygon_zone([[0, 0], [1, 0], [number, 1]])], "hitZones")


def test_form_zone_cannot_reference_a_finite_action_outside_its_form(tmp_path, zone_pack_validator):
    manifest = dynamic_manifest()
    form = manifest["forms"]["default"]
    form["interactionActions"] = ["hello"]
    form["hitZones"] = [_rect_zone(action="manualShowcase")]

    zone_pack_validator.validate(manifest)
    with pytest.raises(ValueError, match=r"forms\.default\.hitZones\.face action must belong to its form"):
        _pack(tmp_path, manifest)


def test_form_zone_override_and_explicit_empty_replace_root(peer_pack, zone_pack_validator):
    manifest, _ = peer_pack
    zone_pack_validator.validate(manifest)
    assert catalog_for(peer_pack).hit_zones_for("default") == ()
    manifest["hitZones"] = [_rect_zone("rootZone")]
    blue = manifest["forms"]["blue"]
    blue["representativeAction"] = "manualShowcase"
    blue["interactionActions"] = ["hello"]
    blue["hitZones"] = [_rect_zone("newZone", action="manualShowcase", voiceTrigger="hit:customZone")]
    manifest["forms"]["green"]["hitZones"] = []

    zone_pack_validator.validate(manifest)
    catalog = catalog_for(peer_pack)
    inherited, = catalog.hit_zones_for("default")
    override, = catalog.hit_zones_for("blue")
    assert (inherited.id, inherited.voice_trigger) == ("rootZone", "hit:rootZone")
    assert (override.id, override.voice_trigger) == ("newZone", "hit:customZone")
    assert catalog.hit_zones_for("green") == ()


def _body_hit(x, y, *, instance_id="primary", form_id="default"):
    return BodyHit(instance_id, 1, form_id, x, y, (0.0, 0.0))


def test_hit_zone_contains_rectangle_and_concave_polygon_including_edges():
    rect, triangle, concave = parse_hit_zones([
        _rect_zone("rect", rect=[0.58, 0.25, 0.29, 0.5]),
        _polygon_zone([[0, 0], [1, 0], [0, 1]]) | {"id": "triangle"},
        _polygon_zone([[0, 0], [1, 0], [1, 1], [0.5, 0.5], [0, 1]]) | {"id": "concave"},
    ], "hitZones")
    resolver = HitZoneResolver()

    assert resolver.resolve(_body_hit(0.87, 0.75), (rect,)).zone is rect
    assert resolver.resolve(_body_hit(0.87001, 0.75), (rect,)).zone is None
    assert resolver.resolve(_body_hit(0.25, 0.75), (triangle,)).zone is triangle
    assert resolver.resolve(_body_hit(0.25, 0.75001), (triangle,)).zone is None
    assert resolver.resolve(_body_hit(0.5, 0.25), (concave,)).zone is concave
    assert resolver.resolve(_body_hit(0.5, 0.75), (concave,)).zone is None
    assert resolver.resolve(_body_hit(-0.01, 0.1), (concave,)).zone is None


def test_zone_priority_declaration_order_and_cooldown_are_resolved_once():
    base, first, tied = parse_hit_zones([
        _rect_zone("base", priority=-1, rect=[0, 0, 1, 1]),
        _rect_zone("first", priority=5, cooldownMs=300),
        _rect_zone("tied", priority=5),
    ], "hitZones")
    now = [10.0]
    resolver = HitZoneResolver(clock=lambda: now[0])
    hit = _body_hit(0.5, 0.5)

    initial = resolver.resolve(hit, (base, first, tied))
    assert initial.zone is first and not initial.suppressed
    now[0] = 10.299
    blocked = resolver.resolve(hit, (base, first, tied))
    assert blocked.zone is first and blocked.suppressed
    assert resolver.resolve(_body_hit(0.9, 0.9), (base, first, tied)).zone is base
    assert not resolver.resolve(replace(hit, instance_id="second"), (base, first, tied)).suppressed
    assert not resolver.resolve(replace(hit, form_id="outfit"), (base, first, tied)).suppressed
    now[0] = 10.3
    assert not resolver.resolve(hit, (base, first, tied)).suppressed
    assert resolver.resolve(hit, (base, tied, first)).zone is tied


@pytest.fixture(scope="module")
def zone_voice_validator():
    return _schema_validator("voice-pack.schema.json")


@pytest.mark.parametrize("fields", [
    {"triggers": ["hit:"]},
    {"triggers": ["hit:Face"]},
    {"triggers": ["other:face"]},
    {"triggers": ["hit:face:eye"]},
    {"triggers": ["hit:face\n"]},
    {"triggers": ["hit:" + "a" * 65]},
    {"triggers": ["hit:face", "hit:face"]},
    {"id": "hit:face"},
    {"category": "hit:face"},
    {"file": "voice_hit:face.wav"},
])
def test_zone_voice_trigger_syntax_is_confined_to_trigger_fields(voice_assets, zone_voice_validator, fields):
    directory, pet = voice_assets
    document = _write_voice(directory, [_clip() | fields])

    assert not zone_voice_validator.is_valid(document)
    with pytest.raises(ValueError, match="voice.json clip"):
        load_voice_pack(directory, pet)


def test_zone_voice_prefers_one_eligible_line_then_the_existing_click_policy(voice_assets, zone_voice_validator):
    directory, pet = voice_assets
    document = _write_voice(directory, [
        _clip(actions=["hello"], triggers=["hit:face", "hit:face_Right-2", "hit:" + "a" * 64]),
        _clip("second", triggers=["click"]),
        _clip("third", actions=["manualShowcase"], forms=["default"]),
    ])
    zone_voice_validator.validate(document)
    pack = load_voice_pack(directory, pet)
    selector = VoiceClipSelector(rng=Random(3))
    preferred = {"form_id": "default", "action_id": "hello", "triggers": ("hit:face", "click")}

    assert selector.select(pack, **preferred).id == "first"
    assert selector.select(pack, **(preferred | {"triggers": ("click", "hit:face")})).id == "second"
    assert selector.select(pack, **preferred, clip_id="second").id == "second"
    assert selector.select(pack, **preferred, clip_id="third") is None

    disabled = replace(pack, clips=(replace(pack.clips[0], weight=0), *pack.clips[1:]))
    assert selector.select(disabled, **preferred).id == "third"
    assert selector.select(pack, **(preferred | {"action_id": "manualShowcase"})).id == "second"
    assert selector.select(pack, form_id="default", trigger="click").id != "second"


@pytest.fixture
def transformation_pet(repo_root):
    directory = repo_root / "src/shiyi_desktop_pet/resources/pets/nangongwan"
    definition = PetRegistry._load_definition(directory, is_bundled=False)
    action = "moonlitChestnut"
    line, fallback, *_ = definition.voice_pack.clips
    tagged = replace(line, actions=(action,), triggers=("hit:prop",))
    fallback = replace(fallback, actions=(action,), triggers=("click",))
    zones = parse_hit_zones([_rect_zone("prop", action=action)], "hitZones")
    return replace(definition, hit_zones=zones, voice_pack=replace(definition.voice_pack, clips=(fallback, tagged)))


@pytest.mark.parametrize("voice_on_click", [True, False])
def test_instant_form_change_uses_only_the_click_voice_policy(transformation_pet, create_app, voice_on_click):
    pack = transformation_pet.voice_pack
    fallback, tagged = pack.clips
    form_change = replace(fallback, actions=(), forms=(), triggers=("form_change",))
    tagged = replace(tagged, forms=())
    pet = replace(transformation_pet, form_rotation_mode="peerUniform", voice_pack=replace(pack, clips=(form_change, tagged)))
    app, player, _ = create_app(_StaticPetRegistry(pet), pet_id=pet.pet_id,
                                form_switch_mode="instant", voice_on_click_enabled=voice_on_click)
    instance = app.primary_instance
    app.handle_body_click(BodyHit(instance.instance_id, instance.generation, instance.stable_form_id, 0.5, 0.5, (5, 5)))
    assert instance.stable_form_id == "moonlitRooftop"
    if voice_on_click:
        assert player.play.call_count == 1 and player.play.call_args.args[0] == tagged.file
    else:
        player.play.assert_not_called()


def test_zone_click_line_continues_through_its_own_transformation(transformation_pet, create_app, monkeypatch):
    definition = transformation_pet
    _, tagged = definition.voice_pack.clips
    action, = tagged.actions
    app, player, _ = create_app(_StaticPetRegistry(definition), pet_id=definition.pet_id, form_switch_mode="instant")
    instance = app.instance_router.primary_instance
    clock = [1_000]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    hit = BodyHit(instance.instance_id, instance.generation, instance.stable_form_id, 0.5, 0.5, (0.0, 0.0))

    app.handle_body_click(hit)

    token = app.voice.utterance_id
    assert app.timeline.action == action
    assert app.voice.busy and player.play.call_args.args[0] == tagged.file
    assert player.play.call_count == 1
    player.release_media.reset_mock()

    # A second press on the entrance samples the outgoing form. Its delayed
    # confirmation must never play a random action or a line on the new form.
    window = app.window
    window.set_frame(app.catalog.rendered_frame(action, 0), 100)
    position = window._scaled_body_rect.center()
    assert window.body_hit_test(position)
    _send_left(window, position, QEvent.Type.MouseButtonPress)
    _send_left(window, position, QEvent.Type.MouseButtonRelease)
    assert window._single_click_timer.isActive()
    captured = []
    window.body_clicked.connect(captured.append)

    entrance_ms = app.catalog.spec(action).cycle_ms
    assert entrance_ms < tagged.duration_ms
    clock[0] += entrance_ms + 1
    app._animation_tick()

    assert app._current_form() == "moonlitRooftop"
    window._single_click_timer.stop()
    window._confirm_single_click()
    transition_hit, = captured
    assert transition_hit.form_id == hit.form_id and not transition_hit.zone_eligible
    assert app.voice.busy and app.voice.utterance_id == token
    assert player.play.call_count == 1
    player.release_media.assert_not_called()


def _send_left(window, position, event_type):
    buttons = Qt.MouseButton.NoButton if event_type == QEvent.Type.MouseButtonRelease else Qt.MouseButton.LeftButton
    event = _mouse_event(event_type, position, window.mapToGlobal(position), Qt.MouseButton.LeftButton, buttons)
    if event_type == QEvent.Type.MouseButtonRelease:
        window.mouseReleaseEvent(event)
    else:
        window.mousePressEvent(event)


def _confirm_click(window, position):
    _send_left(window, position, QEvent.Type.MouseButtonPress)
    _send_left(window, position, QEvent.Type.MouseButtonRelease)
    assert window._single_click_timer.isActive()
    window._single_click_timer.stop()
    window._confirm_single_click()


@pytest.mark.parametrize("render_path", ["strip", "scaled", "layers"])
@pytest.mark.parametrize(("pixel_ratio", "dpr"), [(1.0, 1.0), (3.0, 1.75)])
def test_canonical_pixel_from_rendered_body_before_press_replaces_frame(
    qtbot, tmp_path, monkeypatch, render_path, pixel_ratio, dpr,
):
    pet = _mirror_strip_catalog(tmp_path)._definition
    if render_path == "layers":
        # An effect one cell to the right of the original body ends up on its left after composition.
        actions = []
        for action in pet.actions:
            body = action.layers[0]
            layers = (body, replace(body, hit_test=False, offset_x=64))
            actions.append(replace(action, layers=layers))
        pet = replace(pet, actions=tuple(actions))
    catalog = AnimationCatalog.load_definition(replace(pet, pixel_ratio=pixel_ratio))
    scale = 150
    if render_path == "strip":
        pixels = scale_surface(catalog.rendered_frame("burstRight", 0), scale, dpr)
        frame = catalog.make_strip_rendered_frame("burstLeft", 0, "full", pixels)
    elif render_path == "scaled":
        frame = catalog.preload_frame("burstLeft", 0, scale_percent=scale, screen_dpr=dpr)
    else:
        frame = catalog.rendered_frame("burstLeft", 0)
    assert frame.mirrored == (render_path == "strip")
    assert frame.canonical_x_flipped and frame.body_only().canonical_x_flipped
    surface = scale_surface(frame, scale, dpr)
    compact = compact_rendered_frame(frame, surface, scale, dpr)
    assert compact.canonical_x_flipped and catalog.rehydrate_frame(compact).canonical_x_flipped

    window = PetWindow(catalog, instance_id="second", use_window_mask=False)
    qtbot.addWidget(window)
    monkeypatch.setattr(window, "devicePixelRatioF", lambda: dpr)
    window.body_hit_context = lambda: (8, "default")
    window.set_frame(frame, scale, preserve_anchor=False, prescaled=surface)
    cell = 64 * (scale / 100) / pixel_ratio
    body_x = cell if render_path == "layers" else 0
    hits = []
    window.body_clicked.connect(hits.append)

    def replace_pressed_frame():
        window.set_frame(catalog.rendered_frame("idle", 0), 100)
        window.body_hit_context = lambda: (9, "other")

    window.body_pressed.connect(replace_pressed_frame)
    transparent = QPointF(body_x + cell * 0.25, cell * 0.4)
    assert not window.body_hit_test(transparent)
    _send_left(window, transparent, QEvent.Type.MouseButtonPress)
    _send_left(window, transparent, QEvent.Type.MouseButtonRelease)
    assert not window._single_click_timer.isActive()
    assert window.current_frame is frame
    if render_path == "layers":
        # Visible VFX in the left cell cannot create a BodyHit.
        assert frame.image.pixelColor(50, 20).alpha() > 0
        assert not window.body_hit_test(QPointF(cell * 0.8, cell * 0.4))

    position = QPointF(body_x + cell * 0.8, cell * 0.4)
    _confirm_click(window, position)
    hit, = hits
    assert (hit.instance_id, hit.generation, hit.form_id) == ("second", 8, "default")
    assert hit.local_pos == (position.x(), position.y())
    width, height = frame.body_image.width(), frame.body_image.height()
    assert hit.nx == (width - 1 - int(0.8 * width) + 0.5) / width
    assert hit.ny == (int(0.4 * height) + 0.5) / height


@pytest.mark.parametrize("intent", ["drag", "double", "right", "cancel", "reload", "close"])
def test_other_pointer_intents_discard_captured_hit(qtbot, intent):
    catalog = AnimationCatalog.load_pet("shiyi")
    window = PetWindow(catalog)
    qtbot.addWidget(window)
    window.set_frame(catalog.rendered_frame("idle", 0), 100)
    hits, actions = [], []
    window.body_clicked.connect(hits.append)
    window.action_requested.connect(actions.append)
    position = QPointF(55, 55)
    _send_left(window, position, QEvent.Type.MouseButtonPress)
    if intent == "drag":
        moved = position + QPointF(100, 0)
        event = _mouse_event(QEvent.Type.MouseMove, moved, window.mapToGlobal(moved),
                             Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        window.mouseMoveEvent(event)
    elif intent == "cancel":
        window.cancel_pending_click()
    _send_left(window, position, QEvent.Type.MouseButtonRelease)
    if intent == "double":
        qtbot.mouseDClick(window, Qt.MouseButton.LeftButton, pos=position.toPoint())
    elif intent == "right":
        qtbot.mousePress(window, Qt.MouseButton.RightButton, pos=position.toPoint())
    elif intent == "reload":
        window.set_catalog(catalog)
    elif intent == "close":
        window.close()
    assert not window._single_click_timer.isActive()
    assert hits == []
    assert actions == ([ActionId.JUMP] if intent == "double" else [])


def test_bundled_shiyi_hit_zones_dispatch_once_to_the_clicked_instance(two_pets, monkeypatch):
    app, primary, secondary, *_ = two_pets
    assert secondary.catalog.voice_pack is None
    window = secondary.window
    idle_frames = secondary.catalog.rendered_frames("idle")
    calls = []
    original = secondary.trigger_action

    def record(action, **kwargs):
        calls.append(action)
        original(action, **kwargs)

    monkeypatch.setattr(secondary, "trigger_action", record)
    for x, y, expected in ((55, 55, "review"), (57, 191, "waving"), (110, 135, "failed")):
        assert all(frame.body_image.pixelColor(x, y).alpha() > 0 for frame in idle_frames)
        window.set_frame(idle_frames[0], 100)
        _confirm_click(window, QPointF(x, y))
        assert secondary.current_action == expected
        window.set_frame(idle_frames[0], 100)
        _confirm_click(window, QPointF(x, y))
    assert calls == ["review", "waving", "failed"]
    assert primary.current_action == "idle"

    # An opaque tail pixel is outside every zone and keeps the ordinary random-click behavior.
    window.set_frame(idle_frames[0], 100)
    _confirm_click(window, QPointF(152, 32))
    assert calls[-1] is ActionId.RANDOM
    assert len(calls) == 4

    hit = BodyHit(secondary.instance_id, secondary.generation, "default", 0.3, 0.3, (55, 55))
    app.handle_body_click(replace(hit, generation=secondary.generation + 1))
    app.handle_body_click(replace(hit, form_id="earlierForm"))
    secondary.handle_body_click(replace(hit, instance_id=primary.instance_id))
    assert len(calls) == 4


def test_inherited_action_pool_filters_before_weighted_choice(two_pets, monkeypatch):
    _, _, pet, *_ = two_pets
    actions = tuple(HitZoneActionChoice(action, weight) for action, weight in (
        ("unavailable", 100), ("waving", 2), ("review", 3),
    ))
    zone = HitZoneDefinition("paw", (0, 0, 1, 1), None, 0, actions, 0, "hit:paw")
    monkeypatch.setattr(pet.catalog, "hit_zones_for", lambda form: (zone,))
    select = Mock(side_effect=[0, 1, 2, 4])
    monkeypatch.setattr(pet.rng, "randrange", select)
    dispatch = Mock()
    monkeypatch.setattr(pet, "trigger_action", dispatch)
    hit = BodyHit(pet.instance_id, pet.generation, "default", 0.4, 0.5, (40, 50))
    for expected in ("waving", "waving", "review", "review"):
        pet.handle_body_click(hit)
        select.assert_called_with(5)
        dispatch.assert_called_with(expected, target_form="default", from_single_click=True, click_triggers=("hit:paw", "click"))
    monkeypatch.setattr(pet.catalog, "forms_for_action", lambda action: ())
    pet.handle_body_click(hit)
    dispatch.assert_called_with(ActionId.RANDOM, target_form=None, from_single_click=True, click_triggers=("hit:paw", "click"))
