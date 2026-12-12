"""Read-only presentation model. All mutations go back through MenuCommand."""

from dataclasses import dataclass

from PySide6.QtGui import QColor

from ..menu_controller import MenuCommand
from ..models import ActionId, ActionRole, PetDefinition
from ..settings import MAX_SCALE_PERCENT, MIN_SCALE_PERCENT
from .theme import make_theme


SCALE_MIN = MIN_SCALE_PERCENT
SCALE_MAX = MAX_SCALE_PERCENT
SCALES = (100, 150, 200, 300)
SPEEDS = (("slow", "缓慢"), ("normal", "标准"), ("fast", "轻快"))
INTENSITIES = (("quiet", "安静"), ("standard", "适中"), ("active", "活跃"))
FORM_SWITCH_MODES = (("instant", "直接切换"), ("transition", "完整过渡"))


def toggle(target: str, checked: bool) -> MenuCommand:
    return MenuCommand("toggle", not checked, target)


def capabilities(pet: PetDefinition) -> tuple[str, ...]:
    labels = []
    if pet.pack_tier == "uhd":
        labels.append("母带")
    elif pet.is_hd_pack:
        labels.append("原画")
    if getattr(pet, "installed_addons", ()):
        labels.append("横幅大招")
    for form in pet.forms:
        if form.gaze_action:
            action = next(a for a in pet.actions if a.action_id == form.gaze_action)
            labels.append(f"{action.spec.frame_count} 向注视")
            break
    if len(pet.forms) > 1:
        labels.append(f"{len(pet.forms)} 种形态")
    if any(a.audio_path for a in pet.actions):
        labels.append("动作音效")
    if pet.has_voice:
        labels.append("角色语音")
    if pet.has_music:
        labels.append("形态曲库")
    burst_directions = {a.direction for a in pet.actions if a.role == ActionRole.BURST_MOVE}
    if burst_directions:
        labels.append("双向遁光" if len(burst_directions) == 2 else "遁光")
    if not labels:
        labels.append("桌面互动")
    return tuple(labels)


@dataclass(frozen=True)
class UIState:
    app: object
    instance_id: str | None = None

    @property
    def instance(self):
        return self.app.instance_router.resolve_target(self.instance_id)

    def instance_for_pet(self, pet_id):
        selected = self.instance
        if selected is not None and selected.pet_id == pet_id:
            return selected
        return next(iter(self.app.instance_router.by_pet_id(pet_id)), None)

    @property
    def catalog(self):
        return self.instance.catalog

    @property
    def settings(self):
        return self.instance.settings if self.instance is not None else self.app.settings

    @property
    def snapshot(self):
        return self.app._pet_snapshot

    @property
    def pet_id(self):
        return self.catalog.pet_id if self.instance is not None else ""

    @property
    def form(self):
        return self.instance.multiform.current_form if self.instance is not None else ""

    @property
    def form_label(self):
        return self.label_for_form(self.form) if self.instance is not None else ""

    @property
    def forms(self):
        default = self.catalog.default_form
        return tuple(sorted(self.catalog.forms, key=lambda form: form.key != default))

    @property
    def has_multiple_forms(self):
        return len(self.catalog.forms) > 1

    @property
    def has_voice(self) -> bool:
        return self.catalog.has_voice

    @property
    def _initial_global_music(self):
        # The hub may open before the first window has registered its form.
        music = self.app.music
        return (not self.app._host_started and self.instance is self.app.primary_instance
                and self.instance is not None and music.owner is None and music.has_music)

    @property
    def has_music(self) -> bool:
        return self._initial_global_music or (
            self.instance is not None and self.app.music.has_music_for(self.instance.instance_id)
        )

    @property
    def music_config(self):
        if self._initial_global_music:
            return self.app.music.active_config
        instance = self.instance
        return None if instance is None else self.app.music.config_for(instance.instance_id)

    @property
    def can_import_music(self) -> bool:
        if self._initial_global_music:
            return self.app.music.allow_custom_import
        instance = self.instance
        return instance is not None and self.app.music.can_import_for(instance.instance_id, instance.generation)

    @property
    def has_form_music(self) -> bool:
        config = self.music_config
        return config is not None and config.form_key == self.form

    @property
    def form_music_mode(self) -> str:
        return self.settings.form_music_mode

    @property
    def form_music_label(self) -> str:
        cfg = self.music_config
        return cfg.label if cfg is not None else "凡人音乐"

    @property
    def form_music_tracks(self):
        if self._initial_global_music:
            return self.app.music.tracks
        instance = self.instance
        return () if instance is None else self.app.music.tracks_for(instance.instance_id)

    @property
    def current_music_track(self):
        return self.app.music.current_track

    @property
    def music_paused(self) -> bool:
        return self.app.music.paused

    @property
    def music_playing(self) -> bool:
        return self.app.music.playing

    def label_for_form(self, key):
        return next(form.label for form in self.catalog.forms if form.key == key)

    def form_control_name(self, key):
        # Keep existing keyboard focus and UI automation names for these controls.
        if key == self.catalog.default_form:
            return "restore"
        entry = next((t for t in self.transformations if t.to_form == key), None)
        return f"transformation_{entry.key}" if entry else f"form_{key}"

    def preview(self, pet_id):
        return self.snapshot.previews.get(pet_id)

    def theme(self, pet_id=None):
        pet_id = pet_id or self.pet_id
        preview = self.preview(pet_id)
        return make_theme(self.settings.ui_theme, pet_id,
                          self.form if pet_id == self.pet_id else "default",
                          preview.color if preview else "#68c4ae")

    def cloud_theme(self, accent_color, preview):
        accent = QColor(accent_color)
        sampled = accent.name() if accent.isValid() else (preview.color if preview else "#68c4ae")
        return make_theme(self.settings.ui_theme, "", "default", sampled)

    @property
    def transformations(self):
        return tuple(t for t in self.catalog.transformations if t.show_in_menu)

    @property
    def interactions(self):
        return self.interactions_for(self.form)

    @property
    def _helper_actions(self):
        helpers = set()
        for t in self.catalog.transformations:
            helpers.add(t.enter_action)
            helpers.add(t.exit_action)
        for action_id in self.catalog.action_ids:
            definition = self.catalog.definition(action_id)
            if definition.takeoff_action:
                helpers.add(definition.takeoff_action)
            if definition.land_action:
                helpers.add(definition.land_action)
        return helpers

    def interactions_for(self, form, *, include_hidden=False):
        excluded = self._helper_actions | {self.catalog.idle_action_for(form)}
        candidates = tuple(
            action for action in self.catalog.interaction_actions_for(form)
            if action not in excluded
        )
        visible = tuple(
            action for action in candidates
            if self.catalog.definition(action).show_in_menu
        )
        if visible and not include_hidden:
            return visible
        # Forms whose resident clips omit showInMenu for legacy flat menus
        # still surface their non-helper interactions directly.
        return visible or candidates

    @property
    def movements(self):
        return self.movements_for(self.form)

    def movements_for(self, form):
        left = self.catalog.movement_actions_for(form, -1)
        right = self.catalog.movement_actions_for(form, 1)
        items = []
        for actions, arrow in ((left, "左"), (right, "右")):
            for action in actions:
                if action.show_in_menu:
                    burst = action.role == ActionRole.BURST_MOVE
                    items.append((action.action_id, f"{arrow}遁" if burst else f"向{arrow}"))
        items.insert(len([a for a in left if a.show_in_menu]), (self.catalog.idle_action_for(form), "待机"))
        return tuple(items)

    @property
    def extra_actions(self):
        # A data-only pack may publish an action outside every form's autoplay
        # pool. Keep manually playable actions reachable in the control room.
        bound = {t.enter_action for t in self.transformations}
        for form in self.catalog.forms:
            bound.add(form.idle_action)
            bound.update(form.interaction_actions)
            for direction in (-1, 1):
                bound.update(a.action_id for a in self.catalog.movement_actions_for(form.key, direction))
        return tuple(action for _, action in self.catalog.action_menu_items() if action not in bound)

    @property
    def any_gaze(self):
        return any(f.gaze_action is not None for f in self.catalog.forms)

    @property
    def gaze_here(self):
        return self.catalog.supports_gaze_for(self.form)

    @property
    def wander_reason(self):
        instance = self.instance
        if not instance.motion.can_wander(instance):
            return "此形态暂停"
        if instance._fixed_look_degrees is not None:
            return "固定注视时暂停"
        if self.gaze_here and self.settings.gaze_enabled and self.settings.gaze_mode == "always":
            return "始终注视时暂停"
        return ""

    def action_detail(self, action):
        definition = self.catalog.definition(action)
        spec = self.catalog.spec(action)
        duration = (spec.cycle_ms * (spec.loops or 1) + spec.hold_ms) / 1000
        timing = f"{duration:g} 秒" if spec.loops else f"每轮 {duration:g} 秒，循环"
        parts = [f"{spec.frame_count} 帧", timing, f"清单权重 {definition.autoplay_weight}",
                 f"冷却 {definition.cooldown_ms / 1000:g} 秒"]
        if definition.audio_path:
            mode = "循环" if definition.audio_loop else "单次"
            parts.append(f"音量 {definition.audio_volume:.0%}（{mode}）")
        return " · ".join(parts)

    def shortcut(self, action):
        instance = self.instance
        if instance is None:
            return ""
        shortcuts = instance.effective_digit_shortcuts()
        return next((
            str(digit) for digit in range(1, 10) if shortcuts.get(digit) == action
        ), "")

    def digit_shortcut_labels(self):
        instance = self.instance
        return instance.effective_digit_shortcut_labels() if instance is not None else ()

    def double_click_label(self):
        instance = self.instance
        action = instance.double_click_action() if instance is not None else None
        return self.catalog.definition(action).label if action is not None else None

    def command_help(self):
        descriptions = {}
        def visit(items):
            for item in items:
                if item.command:
                    descriptions[(item.command.kind, item.command.target or item.command.value)] = item.description
                visit(item.children)
        visit(self.instance.menu_controller.items)
        return descriptions

    def scale_label(self, percent):
        w, h = self.catalog.base_body_size(self.form)
        return f"{round(w * percent / 100)}×{round(h * percent / 100)}"

    def toggle_command(self, key):
        return toggle(key, getattr(self.settings, key))

    @property
    def random_command(self):
        return MenuCommand("action", ActionId.RANDOM)
