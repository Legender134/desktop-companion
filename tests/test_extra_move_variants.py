from copy import deepcopy
import json
from pathlib import Path
import random
import shutil

from jsonschema import Draft202012Validator
import pytest

from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.geometry import Point, Rect, Size
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.wander import WanderPlanner
from shiyi_desktop_pet.wander_motion import WanderMotion

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PACK = REPO_ROOT / "tests" / "fixtures" / "pets" / "multiformV4"
SCHEMA = json.loads((REPO_ROOT / "schemas" / "pet-pack.schema.json").read_text(encoding="utf-8"))


def _make_pack_with_extra_moves(tmp_path: Path) -> Path:
    dest = tmp_path / "extraFlightV4"
    shutil.copytree(FIXTURE_PACK, dest)
    manifest_path = dest / "pet.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["id"] = "extraFlightV4"
    # Clone humanMoveRight / humanMoveLeft as rare giant-brush riding flight variants
    right_src = deepcopy(data["actions"]["humanMoveRight"])
    right_src["label"] = "御笔向右"
    right_src["autoplayWeight"] = 2
    right_src["cooldownMs"] = 60000
    data["actions"]["rideRight"] = right_src

    left_src = deepcopy(data["actions"]["humanMoveLeft"])
    left_src["label"] = "御笔向左"
    left_src["mirrorOf"] = "rideRight"
    left_src["autoplayWeight"] = 2
    left_src["cooldownMs"] = 60000
    data["actions"]["rideLeft"] = left_src

    # Add a ratio burst move so we also test choose_ratio_plan weighted normal-move selection
    burst_right = deepcopy(data["actions"]["humanMoveRight"])
    burst_right["label"] = "遁光向右"
    burst_right["role"] = "burstMove"
    burst_right["frameCount"] = 3
    burst_right["layers"][0]["frameMap"] = [0, 1, 0]
    burst_right["loop"] = False
    burst_right["repeatCount"] = 1
    burst_right["autoplayWeight"] = 4
    burst_right["cooldownMs"] = 10000
    burst_right["minDistance"] = 100
    burst_right["travelDistanceRatio"] = 0.4
    burst_right["maxVerticalRatio"] = 0.1
    burst_right.pop("takeoffAction", None)
    burst_right.pop("landAction", None)
    data["actions"]["burstRight"] = burst_right

    burst_left = deepcopy(burst_right)
    burst_left["label"] = "遁光向左"
    burst_left["direction"] = "left"
    burst_left["mirrorOf"] = "burstRight"
    data["actions"]["burstLeft"] = burst_left

    form = data["forms"]["defaultHuman"]
    form["extraMoveRightActions"] = ["rideRight"]
    form["extraMoveLeftActions"] = ["rideLeft"]
    form["burstRightAction"] = "burstRight"
    form["burstLeftAction"] = "burstLeft"
    data["actions"]["humanMoveRight"]["autoplayWeight"] = 18
    data["actions"]["humanMoveLeft"]["autoplayWeight"] = 18

    manifest_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return dest


def test_extra_move_variants_schema_manifest_and_catalog(tmp_path: Path):
    pack_dir = _make_pack_with_extra_moves(tmp_path)
    raw = json.loads((pack_dir / "pet.json").read_text(encoding="utf-8"))
    Draft202012Validator(SCHEMA).validate(raw)

    snapshot = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition).refresh()
    assert snapshot.issues == ()
    definition = snapshot.by_id("extraFlightV4")
    assert definition is not None
    form = next(f for f in definition.forms if f.key == "defaultHuman")
    assert form.extra_move_right_actions == ("rideRight",)
    assert form.extra_move_left_actions == ("rideLeft",)

    catalog = AnimationCatalog.load_definition(definition)
    right_moves = [a.action_id for a in catalog.movement_actions_for("defaultHuman", 1, include_burst=False)]
    assert right_moves == ["humanMoveRight", "rideRight"]
    assert "defaultHuman" in catalog.forms_for_action("rideRight")
    assert "defaultHuman" in catalog.forms_for_action("rideLeft")


def test_extra_move_variants_reject_wrong_direction_or_duplicate(tmp_path: Path):
    pack_dir = _make_pack_with_extra_moves(tmp_path)
    manifest_path = pack_dir / "pet.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["forms"]["defaultHuman"]["extraMoveRightActions"] = ["rideLeft"]
    manifest_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    snap1 = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition).refresh()
    assert snap1.by_id("extraFlightV4") is None
    assert snap1.issues

    data["forms"]["defaultHuman"]["extraMoveRightActions"] = ["humanMoveRight"]
    manifest_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    snap2 = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition).refresh()
    assert snap2.by_id("extraFlightV4") is None
    assert snap2.issues


class _DummyApp:
    def __init__(self, catalog: AnimationCatalog, rng: random.Random, now_ms: int = 100_000):
        self.catalog = catalog
        self._rng = rng
        self._now = now_ms
        self._settings = type("S", (), {"scale_percent": 100, "overrides_for": lambda self, pid: type("O", (), {"action_weights": {}})()})()

    def _current_form(self) -> str:
        return "defaultHuman"

    def _now_ms(self) -> int:
        return self._now

    def _pet_size(self) -> Size:
        return Size(200.0, 200.0)

    def _effective_action_weight(self, action_id: str, default_weight: int) -> int:
        return default_weight


def test_wander_motion_weighted_selection_picks_rare_flight_in_ratio_and_normal_plans(tmp_path: Path):
    pack_dir = _make_pack_with_extra_moves(tmp_path)
    snapshot = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition).refresh()
    assert snapshot.issues == ()
    definition = snapshot.by_id("extraFlightV4")
    assert definition is not None
    catalog = AnimationCatalog.load_definition(definition)
    rng = random.Random(42)
    motion = WanderMotion(WanderPlanner(rng))
    app = _DummyApp(catalog, rng)

    # 1. Ratio plan (with eligible burst weight=4, normal weight=18, rare weight=2 -> total=24)
    counts = {"humanMoveRight": 0, "rideRight": 0, "burstRight": 0}
    area = Rect(0.0, 0.0, 1920.0, 1080.0)
    for _ in range(1200):
        plan = motion.choose_ratio_plan(
            app, Point(100.0, 400.0), Point(500.0, 400.0), 1, area, {}
        )
        assert plan is not None
        counts[plan[0]] += 1
    assert counts["humanMoveRight"] > 750
    assert 50 <= counts["rideRight"] <= 160
    assert 130 <= counts["burstRight"] <= 270

    # 2. Cooldown blocks rare flight while still selecting normal flight
    counts_cd = {"humanMoveRight": 0, "rideRight": 0, "burstRight": 0}
    for _ in range(200):
        plan = motion.choose_ratio_plan(
            app, Point(100.0, 400.0), Point(500.0, 400.0), 1, area, {"rideRight": 95_000}
        )
        assert plan is not None
        counts_cd[plan[0]] += 1
    assert counts_cd["rideRight"] == 0
    assert counts_cd["humanMoveRight"] > 100

    # 3. Non-ratio normal wander (_choose_action) also picks rare flight at ~10%
    normal_counts = {"humanMoveRight": 0, "rideRight": 0}
    for _ in range(1000):
        chosen = motion._choose_action(app, 1, {}, lambda _: None)
        assert chosen in normal_counts
        normal_counts[chosen] += 1
    assert normal_counts["humanMoveRight"] > 800
    assert 60 <= normal_counts["rideRight"] <= 150
