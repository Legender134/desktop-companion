from dataclasses import replace

import pytest

from shiyi_desktop_pet.models import PetAutoplayDefinition, PetSequenceStep
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import PetOverrides
from shiyi_desktop_pet.tuning_catalog import TuningCatalog


def metadata(pet_id):
    return PetRegistry._load_definition(resource_root() / "pets" / pet_id, is_bundled=True)


@pytest.mark.parametrize("pet_id", ["ziling", "songyu", "nangongwan", "shiyi"])
def test_every_clip_is_reachable_and_every_bound_direction_is_paired(pet_id):
    pet = metadata(pet_id)
    catalog = TuningCatalog(pet)
    physical = [row for row in catalog.rows if row.command_kind == "action"]
    assert {key for row in physical for key in row.ids} == {action.key for action in pet.actions}
    for form in pet.forms:
        rows = [row for row in physical if row.form == form.key]
        ids = [key for row in rows for key in row.ids]
        assert len(ids) == len(set(ids))
        for left, right in ((form.move_left_action, form.move_right_action),
                            (form.burst_left_action, form.burst_right_action)):
            if left and right:
                assert any(row.ids == (left, right) and "左/右" in row.label for row in rows)
        for key in ids:
            if key.endswith("Left") and (right := key.removesuffix("Left") + "Right") in ids:
                assert any(row.ids == (key, right) for row in rows)


def test_readonly_transformation_contributes_only_when_eligible_for_legacy_random():
    catalog = TuningCatalog(metadata("nangongwan"))
    row = next(row for row in catalog.rows if row.ids == ("moonlitChestnut",))
    assert row.fixed_label and row.bucket == "interaction"
    assert catalog.pool_weight(row, PetOverrides(), auto_form_switch_enabled=True) == 5
    assert catalog.pool_weight(row, PetOverrides(), auto_form_switch_enabled=False) == 0
    assert catalog.pool_weight(row, PetOverrides(form_weights={"default": 10}), auto_form_switch_enabled=True) == 0


def test_unweighted_interaction_pool_exposes_actual_legacy_weight_and_can_be_disabled():
    pet = metadata("shiyi")
    catalog = TuningCatalog(replace(pet, actions=tuple(replace(a, autoplay_weight=0) for a in pet.actions)))
    row = next(row for row in catalog.rows if row.ids == ("waving",))
    assert catalog.defaults_for("default")["waving"] == 1
    muted_weight = PetOverrides(action_weights={"waving": 0}).normalized(catalog)
    assert muted_weight.action_weights == {"waving": 0}
    assert catalog.pool_weight(row, muted_weight, auto_form_switch_enabled=True) == 0


def test_script_matrix_mass_respects_steps_and_destination_exclusions():
    pet = metadata("songyu")
    sequence = replace(pet.sequences[0], autoplay=PetAutoplayDefinition("shows", 12, 100, 100, ()),
                       steps=(PetSequenceStep("blowTea", 1, 0, "bell", True),))
    catalog = TuningCatalog(replace(pet, sequences=(sequence,)))
    row = next(row for row in catalog.rows if row.command_kind == "sequence")
    def mass(overrides):
        return catalog.pool_weight(row, overrides, auto_form_switch_enabled=True)
    assert mass(PetOverrides()) == 12
    assert mass(PetOverrides(action_weights={sequence.key: 70})) == 70
    assert mass(PetOverrides(action_weights={sequence.key: 70, "blowTea": 0})) == 0
    assert mass(PetOverrides(form_weights={"bell": 0})) == 0
    assert mass(PetOverrides(form_weights=dict.fromkeys(catalog.form_defaults, 0))) == 12
