from collections.abc import Callable
from dataclasses import dataclass

from .models import ActionId, ActionKey, AnimationSpec


@dataclass(frozen=True)
class PlaybackStep:
    frame_index: int
    finished: bool


class AnimationTimeline:
    def __init__(
        self,
        *,
        on_start: Callable[[ActionKey], None] | None = None,
    ) -> None:
        self.action: ActionKey = ActionId.IDLE
        self.started_ms = 0
        self._on_start = on_start

    def start(
        self, action: ActionKey, now_ms: int, *, performed_action: ActionKey | None = None
    ) -> None:
        """Start an authored clip and notify listeners of the animation being shown."""
        self.action = action
        self.started_ms = now_ms
        if self._on_start is not None:
            self._on_start(performed_action if performed_action is not None else action)

    def advance(self, now_ms: int, spec: AnimationSpec) -> PlaybackStep:
        elapsed = max(0, now_ms - self.started_ms)
        cycle_ms = spec.cycle_ms
        if spec.loops is None:
            return PlaybackStep(spec.frame_index_at(elapsed), False)
        animation_ms = cycle_ms * spec.loops
        if elapsed < animation_ms:
            return PlaybackStep(spec.frame_index_at(elapsed), False)
        if elapsed < animation_ms + spec.hold_ms:
            return PlaybackStep(spec.frame_count - 1, False)
        return PlaybackStep(spec.frame_count - 1, True)
