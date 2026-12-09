"""Exercise form capabilities through a real multi-atlas pack and the public UI paths."""

from copy import deepcopy
from dataclasses import replace
import json
import wave

import pytest
from jsonschema import Draft202012Validator
from PIL import Image, ImageDraw
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QAbstractButton

from app_support import _StaticPetRegistry, _controller
from pack_support import dynamic_manifest
from shiyi_desktop_pet._pet_manifest import _load_manifest
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.geometry import Point, Rect
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.wander import WanderTarget


@pytest.fixture
def peer_pack(tmp_path):
    manifest = dynamic_manifest("peers")
    directory = tmp_path / manifest["id"]
    directory.mkdir()
    atlas = manifest["atlases"]["character"]
    atlas.update(cellWidth=8, cellHeight=8)
    manifest["atlases"]["fx"] = {"path": "fx.webp", "cellWidth": 10, "cellHeight": 8}
    actions = manifest["actions"]
    for action in actions.values():
        action["layers"][0].update(anchorX=3, anchorY=5)
    source = manifest["forms"]["default"]
    source.update(burstRightAction="dashRight", burstLeftAction="dashLeft",
                  minDurationMs=11200, maxDurationMs=18700)
    for form, row in (("blue", 4), ("green", 5)):
        idle = form + "Idle"
        actions[idle] = deepcopy(actions["rest"])
        actions[idle]["layers"][0]["row"] = row
        manifest["forms"][form] = dict(source, idleAction=idle, representativeAction=idle)
    for side in ("Right", "Left"):
        key = "blueDash" + side
        actions[key] = deepcopy(actions["dash" + side])
        manifest["forms"]["blue"]["burst" + side + "Action"] = key
    # The global mirror of blueDashLeft is deliberately from another form.
    # The blue pair must still win at a screen edge.
    actions["blueDashLeft"]["mirrorOf"] = "dashRight"
    del manifest["forms"]["green"]["burstRightAction"]
    del manifest["forms"]["green"]["burstLeftAction"]
    actions["spareDash"] = deepcopy(actions["dashRight"])
    actions["swirl"] = {
        "label": "Swirl", "role": "interaction", "frameCount": 3,
        "frameDurations": [80, 90, 110], "audio": "swirl.wav", "audioVolume": 0.6,
        "layers": [{"atlas": "fx", "row": 0, "startColumn": 0, "anchorX": 7, "anchorY": 6,
                    "offsetX": -1, "hitTest": True}],
    }
    manifest["formTransitionEffect"] = {"action": "swirl", "swapFrame": 1}
    manifest["formRotation"] = {"mode": "peerUniform"}
    sheet = Image.new("RGBA", (8 * 8, 6 * 8))
    draw = ImageDraw.Draw(sheet)
    for row in range(6):
        for column in range(8):
            color = {4: "blue", 5: "lime"}.get(row, "red") if column == 0 else "white"
            x, y = 8 * column, 8 * row
            draw.rectangle((x + 2, y + 2, x + 4, y + 4), fill=color)
    sheet.save(directory / atlas["path"], lossless=True)
    effect = Image.new("RGBA", (30, 8))
    effect.putpixel((18, 4), (255, 255, 0, 128))  # same world point as idle pixel (3,3)
    effect.putpixel((11, 1), (255, 255, 0, 255))  # outside the body
    effect.save(directory / "fx.webp", lossless=True)
    with wave.open(str(directory / "swirl.wav"), "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(4480))
    path = directory / "pet.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return manifest, path


def catalog_for(peer_pack):
    manifest, path = peer_pack
    return AnimationCatalog.load_definition(_load_manifest(manifest, path, is_bundled=False))


@pytest.fixture
def flight_pack(peer_pack):
    manifest, path = peer_pack
    forms, actions = manifest["forms"], manifest["actions"]
    for action in actions.values():
        for layer in action["layers"]:
            if layer["atlas"] == "character":
                layer["anchorX"] = 4
    for form in ("whiteForm", "lanternFarewell"):
        forms[form] = deepcopy(forms["blue"])
    for form, bindings in forms.items():
        for side in ("Right", "Left"):
            move, burst = form + "Move" + side, form + "Burst" + side
            lift, land = form + "Lift" + side, form + "Land" + side
            for key in (lift, land):
                actions[key] = deepcopy(actions["manualShowcase"])
            actions[move] = dict(actions["walk" + side], takeoffAction=lift, landAction=land)
            actions[burst] = dict(actions["dash" + side])
            if side == "Left":
                actions[move]["mirrorOf"] = form + "MoveRight"
                actions[burst]["mirrorOf"] = form + "BurstRight"
            bindings["move" + side + "Action"] = move
            bindings["burst" + side + "Action"] = burst
    manifest["sequences"] = {
        "journey": {"label": "御风起落巡游", "showInMenu": True, "currentFormAction": "moveRight", "repeatCount": 2},
        "dash": {"label": "化虹遁光", "showInMenu": True, "currentFormAction": "burstRight"},
    }
    return manifest, path


@pytest.mark.parametrize(("mode", "edge"), [
    ("instant", False), ("instant", True), ("transition", False), ("transition", True),
])
def test_current_form_cruise_and_manual_burst_alias_in_all_five_forms(qapp, flight_pack, mode, edge):
    manifest, path = flight_pack
    pet = _load_manifest(manifest, path, is_bundled=False)
    app, *_ = _controller(qapp, pet_registry=_StaticPetRegistry(pet), settings=AppSettings(
        pet_id=pet.pet_id, gaze_enabled=False, auto_form_switch_enabled=False, sound_enabled=False,
    ))
    now = [100]
    app._now_ms = lambda: now[0]
    app._current_screen_area = lambda: Rect(0, 0, 2194, 1186)
    start = Point(2185 if edge else 200, 175)
    side = "Left" if edge else "Right"

    def tick(delta):
        now[0] += delta
        app._animation_tick()

    try:
        for form in manifest["forms"]:
            app.dispatch_menu(MenuCommand("form_switch_mode", "instant"))
            app.dispatch_menu(MenuCommand("form", form))
            app.dispatch_menu(MenuCommand("form_switch_mode", mode))
            app._move_window(start)
            app.dispatch_menu(MenuCommand("sequence", "journey"))
            for phase in ("Lift", "Move", "Move", "Land"):
                assert app._current_form() == form
                assert app.behavior.current_action == form + phase + side
                timing = app.catalog.spec(app.timeline.action)
                tick(timing.cycle_ms * (timing.loops or 1) + timing.hold_ms)
            assert app.current_action == app.catalog.idle_action_for(form)
            assert app._current_form() == form
            assert (app._pet_position().x - start.x) * (-1 if edge else 1) > 0

            traces = []
            for command in (MenuCommand("action", form + "BurstRight"), MenuCommand("sequence", "dash")):
                app._move_window(start)
                app.dispatch_menu(command)
                actual = app.behavior.current_action
                assert actual == form + "Burst" + side
                assert not app.multiform.playing_sequence
                target = app._manual_burst_target
                tick(405)
                midway = app._pet_position()
                assert min(start.x, target.x) < midway.x < max(start.x, target.x)
                app.trigger_action(app.catalog.idle_action_for(form))
                assert app._pet_position() == midway and app._manual_burst_target is None
                traces.append((actual, target, midway))
            assert traces[0] == traces[1]
            app._move_window(start)
            app.dispatch_menu(MenuCommand("sequence", "dash"))
            tick(app.catalog.spec(form + "Burst" + side).cycle_ms)
            assert app._pet_position() == Point(round(target.x), target.y)
            assert app.current_action == app.catalog.idle_action_for(form)
            assert app._current_form() == form
    finally:
        app.shutdown()


@pytest.mark.parametrize("change", [
    {"steps": [{"action": "walkRight", "repeatCount": 1, "holdMs": 0, "safeStopAfter": True}]},
    {"currentFormAction": "idle"}, {"repeatCount": 0},
    {"currentFormAction": "burstLeft", "repeatCount": 2},
])
def test_current_form_sequence_schema_matches_parser(flight_pack, repo_root, change):
    manifest, path = flight_pack
    schema = json.loads((repo_root / "schemas/pet-pack.schema.json").read_text(encoding="utf8"))
    validator = Draft202012Validator(schema)
    assert validator.is_valid(manifest)
    manifest["sequences"]["journey"].update(change)
    assert not validator.is_valid(manifest)
    with pytest.raises(ValueError, match="sequences.journey"):
        _load_manifest(manifest, path, is_bundled=False)


def test_current_form_alias_requires_the_binding_in_every_form(flight_pack):
    manifest, path = flight_pack
    del manifest["forms"]["green"]["burstRightAction"]
    with pytest.raises(ValueError, match="burstRight.*green"):
        _load_manifest(manifest, path, is_bundled=False)


def test_queued_current_form_cruise_binds_at_start(qapp, flight_pack):
    manifest, path = flight_pack
    pet = _load_manifest(manifest, path, is_bundled=False)
    app, *_ = _controller(qapp, pet_registry=_StaticPetRegistry(pet), settings=AppSettings(
        pet_id=pet.pet_id, sound_enabled=False, form_switch_mode="transition",
    ))
    try:
        app._current_screen_area = lambda: Rect(0, 0, 2194, 1186)
        app._move_window(Point(100, 100))
        app.dispatch_menu(MenuCommand("form", "green"))
        app.dispatch_menu(MenuCommand("sequence", "journey"))
        assert app.current_action == "swirl" and app._current_form() == "default"
        app._advance_manual(app.timeline.started_ms + app.catalog.spec("swirl").cycle_ms)
        assert app._current_form() == "green" and app.current_action == "greenLiftRight"
    finally:
        app.shutdown()


def test_local_cruise_keeps_an_existing_nonpeer_residence_deadline(qapp, flight_pack):
    manifest, path = flight_pack
    del manifest["formRotation"]
    pet = _load_manifest(manifest, path, is_bundled=False)
    app, *_ = _controller(qapp, pet_registry=_StaticPetRegistry(pet), settings=AppSettings(
        pet_id=pet.pet_id, sound_enabled=False, form_switch_mode="instant",
    ))
    clock = [100]
    app._now_ms = lambda: clock[0]
    try:
        app.dispatch_menu(MenuCommand("form", "green"))
        deadline = app.multiform.idle_exit_deadline_ms
        assert deadline is not None
        app.dispatch_menu(MenuCommand("form_switch_mode", "transition"))
        app.dispatch_menu(MenuCommand("sequence", "journey"))
        for _ in range(4):
            timing = app.catalog.spec(app.timeline.action)
            clock[0] += timing.cycle_ms * (timing.loops or 1) + timing.hold_ms
            app._advance_manual(clock[0])
        assert app._current_form() == "green"
        assert app.multiform.idle_exit_deadline_ms == deadline
    finally:
        app.shutdown()


def test_bursts_opt_in_pack_wide_but_each_binding_is_independent(peer_pack):
    manifest, _ = peer_pack
    forms = manifest["forms"]
    forms["green"]["burstLeftAction"] = "blueDashLeft"
    manifest["actions"]["walkRight"]["autoplayWeight"] = 0
    del forms["green"]["moveRightAction"], forms["green"]["moveLeftAction"]
    catalog = catalog_for(peer_pack)
    assert [a.key for a in catalog.movement_actions_for("blue", 1)] == ["walkRight", "blueDashRight"]
    assert [a.key for a in catalog.movement_actions_for("blue", 1, include_burst=False)] == ["walkRight"]
    assert [a.key for a in catalog.movement_actions_for("green", -1)] == ["blueDashLeft"]
    assert catalog.movement_actions_for("green", 1) == ()
    assert catalog.allows_wander_for("green")
    assert catalog.forms_for_action("blueDashLeft") == ("blue", "green")
    assert catalog.forms_for_action("dashRight") == ("default",)
    assert catalog.forms_for_action("spareDash") == ()
    assert "spareDash" not in dict(catalog.action_menu_items("blue")).values()

    for form in forms.values():
        form.pop("burstLeftAction", None)
        form.pop("burstRightAction", None)
    legacy = catalog_for(peer_pack)
    assert [a.key for a in legacy.movement_actions_for("blue", 1)] == ["walkRight"]
    assert [a.key for a in legacy.movement_actions_for("blue", -1)] == ["walkLeft", "dashLeft", "blueDashLeft"]
    assert legacy.forms_for_action("spareDash") == ("default",)


@pytest.mark.parametrize(("section", "updates", "error", "schema_ok"), [
    ("blue", {"burstRightAction": "missing"}, "burstRightAction", True),
    ("blue", {"burstRightAction": "walkRight"}, "burstRightAction", True),
    ("blue", {"burstLeftAction": "dashRight"}, "burstLeftAction", True),
    ("blue", {"burstRightAction": 12}, "safe ids", False),
    ("blue", {"minDurationMs": 20000}, "cannot exceed", True),
    ("blue", {"maxDurationMs": True}, "durations|minDurationMs", False),
    ("blue", {"maxDurationMs": 1200001}, "minDurationMs", False),
    ("formRotation", {"mode": "weighted"}, "formRotation", False),
    ("formRotation", {"extra": 1}, "formRotation", False),
    ("formTransitionEffect", {"action": "missing"}, "authored action", True),
    ("formTransitionEffect", {"swapFrame": 3}, "swapFrame", True),
    ("formTransitionEffect", {"swapFrame": -1}, "swapFrame", False),
    ("formTransitionEffect", {"swapFrame": False}, "swapFrame", False),
    ("formTransitionEffect", {"typo": 2}, "swapFrame", False),
])
def test_schema_and_runtime_form_contract(peer_pack, repo_root, section, updates, error, schema_ok):
    manifest, path = peer_pack
    target = manifest["forms"]["blue"] if section == "blue" else manifest[section]
    target.update(updates)
    schema = json.loads((repo_root / "schemas/pet-pack.schema.json").read_text(encoding="utf-8"))
    assert Draft202012Validator(schema).is_valid(manifest) == schema_ok
    with pytest.raises(ValueError, match=error):
        _load_manifest(manifest, path, is_bundled=False)


def test_optional_duration_pair_and_legacy_rotation_default(peer_pack):
    manifest, path = peer_pack
    del manifest["formRotation"], manifest["forms"]["blue"]["minDurationMs"]
    with pytest.raises(ValueError, match="minDurationMs"):
        _load_manifest(manifest, path, is_bundled=False)
    del manifest["forms"]["blue"]["maxDurationMs"]
    assert _load_manifest(manifest, path, is_bundled=False).form_rotation_mode == "hubDefault"


def test_transition_compositor_aligns_source_over_and_keeps_idle_hit_mask(peer_pack):
    catalog = catalog_for(peer_pack)
    for quality in ("full", "simplified"):
        for i, form, expected in (
            (0, "blue", (0, 0, 255, 255)), (1, "green", (128, 255, 0, 255)), (2, "green", (0, 255, 0, 255)),
        ):
            frame = catalog.transition_frame("blue", "green", i, quality)
            idle = catalog.rendered_frames(catalog.idle_action_for(form), quality)[0]
            assert frame.body_image == idle.body_image
            assert frame.body_rect.topLeft() - frame.anchor == idle.body_rect.topLeft() - idle.anchor
            assert frame.image.pixelColor(frame.anchor + QPoint(0, -2)).getRgb() == expected
            fx_only = frame.anchor + QPoint(-7, -5)
            assert not frame.body_rect.contains(fx_only)
            assert frame.image.pixelColor(fx_only).alpha() == (255 if i == 1 else 0)
            assert frame is catalog.transition_frame("blue", "green", i, quality)
    assert catalog.transition_frame("blue", "green", 1).identity != catalog.transition_frame("green", "blue", 1).identity
    assert "swirl" not in catalog.showcase_actions()
    assert "swirl" not in dict(catalog.action_menu_items()).values()


def test_transition_compositor_uses_effect_pixel_ratio_with_a_mixed_density_idle(peer_pack):
    manifest, path = peer_pack
    definition = _load_manifest(manifest, path, is_bundled=False)
    ratios = {"blueIdle": 1.0, "swirl": 2.0}
    actions = tuple(replace(action, pixel_ratio=ratios.get(action.key)) for action in definition.actions)
    catalog = AnimationCatalog.load_definition(replace(definition, pixel_ratio=3.0, actions=actions))
    assert catalog.base_body_size("blue") == (8, 8)

    frame = catalog.transition_frame("blue", "green", 0)
    assert frame.pixel_ratio == 2.0
    assert (frame.image.width(), frame.image.height()) == (18, 16)
    assert frame.anchor == QPoint(8, 10)
    assert frame.body_rect.topLeft() - frame.anchor == QPoint(-6, -10)
    assert frame.body_rect.size() == frame.body_image.size()
    assert frame.body_image.pixelColor(6, 6).getRgb() == (0, 0, 255, 255)


def test_burst_only_form_can_wait_for_a_viable_wander(qapp, peer_pack, monkeypatch):
    manifest, path = peer_pack
    green = manifest["forms"]["green"]
    del green["moveLeftAction"], green["moveRightAction"]
    green["burstLeftAction"] = "blueDashLeft"
    definition = _load_manifest(manifest, path, is_bundled=False)
    app, *_ = _controller(qapp, pet_registry=_StaticPetRegistry(definition),
                          settings=AppSettings(pet_id="peers", form_switch_mode="instant"))
    try:
        app.dispatch_menu(MenuCommand("form", "green"))
        monkeypatch.setattr(app, "_now_ms", lambda: 100000)
        monkeypatch.setattr(app, "_current_screen_area", lambda: Rect(0, 0, 1000, 600))
        monkeypatch.setattr(app, "_pet_position", lambda: Point(800, 200))
        monkeypatch.setattr(app._motion.planner, "choose_target",
                            lambda *args, **kwargs: WanderTarget(Point(900, 200), 1))
        assert app.catalog.allows_wander_for("green")
        assert app._motion.plan(app, None)
        assert app._motion.action == "blueDashLeft"
        assert app._motion.direction == -1 and app._motion.target.x < 800
        app._last_action_played_ms["blueDashLeft"] = 100000
        assert not app._motion.plan(app, None)
        assert app._motion.target is None and app._motion.action is None
        assert app._current_form() == "green"
    finally:
        app.shutdown()
        app.window.close()


def test_burst_ui_hotkey_wander_and_edge_reversal_use_current_form(qapp, peer_pack, monkeypatch):
    manifest, path = peer_pack
    manifest["digitShortcuts"] = {"4": "dashRight"}
    manifest["actions"]["walkLeft"]["autoplayWeight"] = 0
    definition = _load_manifest(manifest, path, is_bundled=False)
    app, *_ = _controller(qapp, pet_registry=_StaticPetRegistry(definition),
                          settings=AppSettings(pet_id="peers", gaze_enabled=False, auto_form_switch_enabled=False,
                                               form_switch_mode="instant"))
    try:
        app.dispatch_menu(MenuCommand("form", "blue"))
        monkeypatch.setattr(app, "_current_screen_area", lambda: Rect(0, 0, 1000, 600))
        monkeypatch.setattr(app, "_pet_position", lambda: Point(490, 200))
        app.window.menu_requested.emit(app.window.body_global_rect().center().toPoint())
        popover = app.ui.popover
        left = popover.findChild(QAbstractButton, "move_blueDashLeft")
        assert left.text() == "左遁"
        assert popover.findChild(QAbstractButton, "move_blueDashRight").text() == "右遁"
        assert popover.findChild(QAbstractButton, "move_dashRight") is None
        left.click()
        assert app.current_action == "blueDashLeft"
        app.trigger_action(app.catalog.hotkey_action(4))
        assert (app._current_form(), app.current_action) == ("blue", "blueDashRight")
        monkeypatch.setattr(app._rng, "randint", lambda low, high: high)
        # The just-played left burst must honor its own cooldown first.
        assert app._choose_wander_action(-1, 500) == "walkLeft"
        monkeypatch.setattr(app, "_now_ms", lambda: 90000)
        assert app._choose_wander_action(-1, 500) == "blueDashLeft"
        hub = app.ui.open_hub("actions")
        hub.choose_category("move")
        items = hub.page.action_list
        ids = [items.item(i).data(Qt.ItemDataRole.UserRole) for i in range(items.count())]
        assert "blueDashRight" in ids and "dashRight" not in ids
        items.setCurrentRow(ids.index("blueDashRight"))
        hub.page.play.click()
        assert app.current_action == "blueDashRight"
        monkeypatch.setattr(app, "_pet_position", lambda: Point(0, 200))
        app.trigger_action("blueDashLeft")
        assert app.current_action == "blueDashRight"
        app.dispatch_menu(MenuCommand("form", "green"))
        app.trigger_action("dashRight")
        assert (app._current_form(), app.current_action) == ("green", "greenIdle")
    finally:
        app.shutdown()
        app.window.close()


@pytest.mark.parametrize("oversized", ("offset", "mirror", "scaled_pixel_area"))
def test_transition_rejects_oversize_canvas_before_rendering(peer_pack, monkeypatch, oversized):
    manifest, _ = peer_pack
    actions = manifest["actions"]
    if oversized == "offset":
        actions["swirl"]["layers"][0].update(offsetX=100_000)
    elif oversized == "mirror":
        manifest["formTransitionEffect"]["action"] = "dashLeft"
        actions["dashLeft"]["layers"][0].update(offsetX=10_000)
        for form in manifest["forms"].values():
            actions[form["idleAction"]]["layers"][0].update(offsetX=10_000)
    else:
        # The axis lengths individually fit. Layer scale pushes the union over 256M pixels.
        actions["swirl"]["layers"][0].update(offsetX=16_000, offsetY=16_000, scalePercent=1_000)

    def unexpected_composition(*args, **kwargs):
        pytest.fail("invalid transition geometry must fail before allocating a composed frame")

    monkeypatch.setattr(AnimationCatalog, "_compose_frame", unexpected_composition)
    with pytest.raises(ValueError, match="formTransitionEffect canvas"):
        catalog_for(peer_pack)
