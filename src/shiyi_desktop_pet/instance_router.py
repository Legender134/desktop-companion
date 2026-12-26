"""Keep instance identity, interaction focus, and pointer routing in one place."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, Qt

from .models import ActionId, ActionKey

if TYPE_CHECKING:
    from .pet_instance import PetInstance


@dataclass(frozen=True, slots=True)
class DigitIntent:
    instance_id: str
    generation: int
    digit: int
    form_id: str | None = None
    action: ActionKey | None = None


@dataclass(frozen=True, slots=True)
class InstanceHit:
    instance_id: str
    generation: int
    body_hit: bool
    form_id: str
    digit_actions: tuple[tuple[int, ActionKey], ...]


@dataclass(frozen=True, slots=True)
class InputSnapshot:
    """Input state sampled once on the GUI thread, in front-to-back order."""

    panel_blocks_digits: bool = False
    visible_hits: tuple[InstanceHit, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "visible_hits", tuple(self.visible_hits))

    @property
    def hovered(self) -> bool:
        return any(hit.body_hit for hit in self.visible_hits)

    def digit_intent(self, digit: int) -> DigitIntent | None:
        if self.panel_blocks_digits:
            return None
        for hit in self.visible_hits:
            if hit.body_hit:
                for number, action in hit.digit_actions:
                    if number == digit:
                        return DigitIntent(hit.instance_id, hit.generation, digit, hit.form_id, action)
                # The first solid pet owns the hit even when its slot is empty.
                return None
        return None


class PetInstanceRegistry:
    """Own the GUI-thread registry and the pet windows' stacking order."""

    def __init__(self) -> None:
        self.instances: dict[str, PetInstance] = {}
        self.primary_instance_id: str | None = None
        self.focused_instance_id: str | None = None
        self._stacking_order: list[str] = []
        # One high-water mark covers every retired ID, including instances whose
        # generation advanced independently during a reload.
        self._generation_floor = 0

    def register(self, instance: PetInstance, *, primary: bool = False) -> None:
        instance_id = instance.instance_id
        if instance_id in self.instances:
            raise ValueError(f"duplicate pet instance: {instance_id}")
        if instance.is_closing:
            raise ValueError(f"cannot register a closing pet instance: {instance_id}")
        instance.generation = max(self._generation_floor, instance.generation)
        self._generation_floor = instance.generation + 1
        self.instances[instance_id] = instance
        self._stacking_order.append(instance_id)
        if primary or self.primary_instance_id is None:
            self.primary_instance_id = instance_id

    def unregister(self, instance_id: str) -> PetInstance | None:
        instance = self.instances.pop(instance_id, None)
        if instance is None:
            return None
        self._generation_floor = max(self._generation_floor, instance.generation + 1)
        self._stacking_order.remove(instance_id)
        if self.focused_instance_id == instance_id:
            self.focused_instance_id = None
        if self.primary_instance_id == instance_id:
            self.primary_instance_id = next(iter(self.instances), None)
        return instance

    def get(self, instance_id: str | None) -> PetInstance | None:
        if instance_id is None:
            return None
        instance = self.instances.get(instance_id)
        if instance is None or instance.is_closing:
            return None
        return instance

    def by_pet_id(self, pet_id: str) -> tuple[PetInstance, ...]:
        return tuple(
            instance
            for instance in self.instances.values()
            if instance.pet_id == pet_id and not instance.is_closing
        )

    @property
    def primary_instance(self) -> PetInstance | None:
        return self.get(self.primary_instance_id)

    @property
    def focused_instance(self) -> PetInstance | None:
        return self.get(self.focused_instance_id)

    def note_raised(self, instance_id: str) -> None:
        """Record a raise that the source window already performed."""
        if self.get(instance_id) is not None:
            self._stacking_order.remove(instance_id)
            self._stacking_order.append(instance_id)

    def raise_instance(self, instance_id: str) -> None:
        instance = self.get(instance_id)
        if instance is not None:
            self.note_raised(instance_id)
            instance.window.raise_()

    def visible_instances(self) -> tuple[PetInstance, ...]:
        visible = (
            instance
            for instance_id in reversed(self._stacking_order)
            if (instance := self.get(instance_id)) is not None
            and instance.window.isVisible()
            and not instance.window.isMinimized()
        )
        # Native topmost windows remain above ordinary ones even after the latter are raised.
        return tuple(
            sorted(
                visible,
                key=lambda instance: bool(
                    instance.window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
                ),
                reverse=True,
            )
        )


class InstanceRouter(PetInstanceRegistry):
    """Resolve explicit and focused commands independently of pointer input."""

    def resolve_target(self, instance_id: str | None = None) -> PetInstance | None:
        if instance_id is not None:
            return self.get(instance_id)
        return self.focused_instance or self.primary_instance

    def set_focused(self, instance_id: str) -> None:
        if self.get(instance_id) is not None:
            self.focused_instance_id = instance_id
            self.raise_instance(instance_id)

    def hit_test_global(self, point: QPointF) -> PetInstance | None:
        for instance in self.visible_instances():
            if instance.window.body_hit_test(instance.window.mapFromGlobal(point)):
                return instance
        return None

    def publish_snapshot(
        self, point: QPointF, *, panel_blocks_digits: bool = False
    ) -> InputSnapshot:
        if panel_blocks_digits:
            return InputSnapshot(panel_blocks_digits=True)
        hits = []
        for instance in self.visible_instances():
            instance._presentation.refresh_hover_snapshot(point)
            body_hit = instance.hover_snapshot.hit_test()
            digits = (
                tuple(instance.effective_digit_shortcuts().items())
                if body_hit and instance.digit_input_available() else ()
            )
            hits.append(InstanceHit(instance.instance_id, instance.generation, body_hit, instance.stable_form_id, digits))
        return InputSnapshot(visible_hits=tuple(hits))

    def resolve_digit_intent(self, intent: DigitIntent) -> PetInstance | None:
        instance = self.get(intent.instance_id)
        if (instance is None or instance.is_stale(intent.generation)
                or instance.stable_form_id != intent.form_id
                or not instance.window.isVisible() or instance.window.isMinimized()
                or not instance.digit_input_available()):
            return None
        action = instance.effective_digit_shortcuts().get(intent.digit)
        if action is None or action != intent.action or (action is ActionId.RANDOM) != (intent.action is ActionId.RANDOM):
            return None
        return instance
