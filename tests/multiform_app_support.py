from dataclasses import replace
from pathlib import Path

from PySide6.QtGui import QColor, QImage

from shiyi_desktop_pet.models import (
    ActionRole,
    AnimationSpec,
    PetActionDefinition,
    PetActionLayerDefinition,
    PetAtlasDefinition,
    PetAutoplayDefinition,
    PetCooldownGroupDefinition,
    PetFormDefinition,
    PetSequenceDefinition,
    PetSequenceStep,
    PetStateActionChoice,
    PetTransformationDefinition,
)
from shiyi_desktop_pet.pet_registry import PetDefinition, PetRegistry
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings

from app_support import _StaticPetRegistry, _controller


def _multiform_definition(tmp_path: Path) -> PetDefinition:
    atlas_path = tmp_path / "runtime.webp"
    atlas = QImage(64 * 8, 12 * 8, QImage.Format.Format_RGBA8888)
    atlas.fill(QColor(80, 120, 200, 255))
    for y in range(8):
        for x in range(8, 16):
            atlas.setPixelColor(x, y, QColor(220, 60, 80, 255))
    atlas.setPixelColor(atlas.width() - 1, atlas.height() - 1, QColor(0, 0, 0, 0))
    assert atlas.save(str(atlas_path), "WEBP")
    atlas_definition = PetAtlasDefinition("runtime", atlas_path, 8, 8)

    def action(
        key,
        row,
        frame_count=1,
        *,
        loops=1,
        role=ActionRole.INTERACTION,
        direction=0,
        optional_effect=False,
        inline_effect=False,
    ):
        layers = [
            PetActionLayerDefinition(
                "runtime", row, 0, 4, 8, hit_test=True
            )
        ]
        if optional_effect:
            layers.append(
                PetActionLayerDefinition(
                    "runtime",
                    row,
                    1,
                    4,
                    8,
                    offset_x=12,
                    optional_in_simplified=True,
                )
            )
        if inline_effect:
            layers.append(
                PetActionLayerDefinition(
                    "runtime",
                    row,
                    1,
                    4,
                    8,
                    opacity_percent=50,
                )
            )
        return PetActionDefinition(
            key,
            key,
            key,
            0,
            spec=AnimationSpec(row, frame_count, 100, loops),
            role=role,
            direction=direction,
            layers=tuple(layers),
        )

    actions = (
        action(
            "humanIdle",
            0,
            loops=None,
            role=ActionRole.IDLE,
            inline_effect=True,
        ),
        action("humanRight", 1, loops=None, role=ActionRole.MOVE, direction=1),
        action("humanLeft", 2, loops=None, role=ActionRole.MOVE, direction=-1),
        action("humanGaze", 3, 64, loops=None, role=ActionRole.GAZE),
        action("foxIdle", 4, loops=None, role=ActionRole.IDLE),
        action("foxRight", 5, loops=None, role=ActionRole.MOVE, direction=1),
        action("foxLeft", 6, loops=None, role=ActionRole.MOVE, direction=-1),
        action("changeEnter", 7, 2),
        action("foxResident", 8),
        action("changeExit", 9, 2),
        action("spell", 10, optional_effect=True),
        action("qualitySpell", 10, 2, optional_effect=True),
        action("finalPose", 11),
    )
    forms = (
        PetFormDefinition(
            "human",
            "Human",
            "humanIdle",
            "humanRight",
            "humanLeft",
            "humanGaze",
            "humanIdle",
            ("spell",),
        ),
        PetFormDefinition(
            "whiteFox",
            "White fox",
            "foxIdle",
            "foxRight",
            "foxLeft",
            None,
            "foxIdle",
            ("foxResident",),
        ),
        PetFormDefinition(
            "fullHuman",
            "Full human",
            "humanIdle",
            "humanRight",
            "humanLeft",
            "humanGaze",
            "humanIdle",
            ("spell",),
        ),
    )
    autoplay = PetAutoplayDefinition("rare", 1, 500, 500, ("magic",))
    transformation = PetTransformationDefinition(
        "whiteFoxChange",
        "White fox",
        "human",
        "whiteFox",
        "changeEnter",
        (PetStateActionChoice("foxResident", 1),),
        "changeExit",
        300,
        300,
        True,
        autoplay,
    )
    full_human_transformation = PetTransformationDefinition(
        "fullHumanChange",
        "Full human",
        "human",
        "fullHuman",
        "changeEnter",
        (PetStateActionChoice("foxResident", 1),),
        "changeExit",
        300,
        300,
        True,
        autoplay,
    )
    sequence = PetSequenceDefinition(
        "ritual",
        "Ritual",
        True,
        (
            PetSequenceStep("spell", 2, 50, "whiteFox", True),
            PetSequenceStep("finalPose", 1, 30, "human", True),
        ),
        autoplay,
    )
    leave_as_fox = PetSequenceDefinition(
        "leaveAsFox",
        "Leave as fox",
        False,
        (PetSequenceStep("finalPose", 1, 0, "whiteFox", True),),
    )
    return PetDefinition(
        pet_id="runtime-forms",
        display_name="Runtime forms",
        description="",
        manifest_path=tmp_path / "pet.json",
        is_bundled=False,
        icon_frame=(0, 0),
        actions=actions,
        atlases=(atlas_definition,),
        forms=forms,
        default_form="human",
        transformations=(transformation, full_human_transformation),
        cooldown_groups=(PetCooldownGroupDefinition("magic", 1_000),),
        sequences=(sequence, leave_as_fox),
        icon_atlas="runtime",
    )


def _multiform_controller(qapp, tmp_path, *, settings=None):
    definition = _multiform_definition(tmp_path)
    single_form = PetRegistry(resource_root() / "pets", None).refresh().by_id("shiyi")
    assert single_form is not None
    return _controller(
        qapp,
        settings=settings
        or replace(
            AppSettings(),
            pet_id=definition.pet_id,
            gaze_enabled=False,
            wander_enabled=False,
        ),
        pet_registry=_StaticPetRegistry(definition, single_form),
        catalog_factory=None,
    )
