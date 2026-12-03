import json
from dataclasses import replace
from pathlib import Path
from random import Random
import shutil
from tempfile import TemporaryDirectory

from PySide6.QtCore import QObject, QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QImage

from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.models import (
    ActionRole,
    AnimationSpec,
    PetActionDefinition,
    PetActionLayerDefinition,
    PetAtlasDefinition,
    PetDefinition,
    PetFormDefinition,
    PetStateActionChoice,
    PetTransformationDefinition,
    RenderedFrame,
)
from shiyi_desktop_pet.pet_registry import PetRegistry, PetRegistrySnapshot
from shiyi_desktop_pet.pet_window import PetWindow
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings


class MemorySettingsStore:
    def __init__(self, settings=AppSettings()):
        self.loaded = settings
        self.saved = []

    def load(self):
        return self.loaded

    def save(self, settings):
        self.saved.append(settings)


class FakeHook(QObject):
    digit_pressed = Signal(int)
    hook_failed = Signal(str)

    def __init__(self, hover_hit_test, *, enabled=True, start_error=None):
        super().__init__()
        self.hover_hit_test = hover_hit_test
        self.enabled = enabled
        self.start_error = start_error
        self.started = False
        self.stopped = False
        self.last_error = None

    def start(self):
        if self.start_error is not None:
            raise self.start_error
        self.started = True

    def stop(self):
        self.stopped = True

    def set_enabled(self, enabled):
        self.enabled = enabled


class FakeTray:
    def __init__(self, window, menu_controller, available=True):
        self.window = window
        self.menu_controller = menu_controller
        self.available = available
        self.shown = False
        self.hidden = False
        self.messages = []
        self.companion_icons = []

    def show(self):
        self.shown = True
        return self.available

    def hide(self):
        self.hidden = True

    def show_message(self, title, message, milliseconds=10_000):
        self.messages.append((title, message, milliseconds))
        return self.available

    def set_companion_icon(self, image, display_name):
        self.companion_icons.append((image.copy(), display_name))
        return self.available


class SpyPetWindow(PetWindow):
    def __init__(self, catalog):
        super().__init__(catalog)
        self.show_without_activation = []
        self.raise_calls = 0
        self.activate_calls = 0

    def show(self):
        self.show_without_activation.append(
            self.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        )
        super().show()

    def raise_(self):
        self.raise_calls += 1
        super().raise_()

    def activateWindow(self):
        self.activate_calls += 1
        super().activateWindow()


class FakeStartup:
    def __init__(self):
        self.enabled = False

    def is_enabled(self):
        return self.enabled

    def set_enabled(self, enabled):
        self.enabled = enabled


class GuardSpy:
    def __init__(self, acquired=True):
        self.acquired = acquired
        self.commands = []
        self.closed = False
        self.close_calls = 0
        self._signals = _SignalBox()
        self.command_received = self._signals.command_received

    def acquire(self, command="activate"):
        self.commands.append(command)
        return self.acquired

    def close(self):
        self.close_calls += 1
        self.closed = True


class _SignalBox(QObject):
    command_received = Signal(str)


def _catalog():
    return AnimationCatalog.load_default()


def _wide_effect_frames(frames):
    rendered = []
    for index, frame in enumerate(frames):
        body_width = frame.body_rect.width()
        body_image = QImage(frame.body_image.size(), QImage.Format.Format_RGBA8888)
        body_image.fill(QColor(60, 120, 200, 255))
        image = QImage(
            body_width * 3,
            frame.image.height(),
            QImage.Format.Format_RGBA8888,
        )
        image.fill(QColor(180, 80, 220, 255))
        body_rect = QRect(
            body_width,
            frame.body_rect.y(),
            frame.body_rect.width(),
            frame.body_rect.height(),
        )
        rendered.append(
            RenderedFrame(
                image=image,
                body_image=body_image,
                body_rect=body_rect,
                anchor=frame.anchor + QPoint(body_width, 0),
                identity=("wide-effect", index, frame.identity),
            )
        )
    return tuple(rendered)


def _action(key, label, row, frames, frame_ms, *, loops=1, weight=0, **metadata):
    return PetActionDefinition(
        key,
        key,
        label,
        weight,
        spec=AnimationSpec(row, frames, frame_ms, loops),
        layers=(PetActionLayerDefinition("fixture", row, 0, 96, 208, hit_test=True),),
        **metadata,
    )


def _mirror(action, key, label):
    return replace(
        action,
        key=key,
        action_id=key,
        label=label,
        direction=-1,
        mirror_of=action.action_id,
    )


def _base_actions():
    right = _action(
        "moveRight", "向右", 1, 5, 80,
        loops=None, weight=19, role=ActionRole.MOVE, direction=1,
    )
    return (
        _action("rest", "待机", 0, 3, 180, loops=None, role=ActionRole.IDLE),
        right,
        _mirror(right, "moveLeft", "向左"),
    )


def _fixture_catalog(actions, *, forms=(), transformations=()):
    default_form = PetFormDefinition(
        "default", "待机", "rest", "moveRight", "moveLeft", None, "rest",
        tuple(
            action.action_id for action in actions
            if action.role is ActionRole.INTERACTION
        ),
    )
    width = max(action.spec.frame_count for action in actions)
    height = max(action.spec.row for action in actions) + 1
    atlas = QImage(width * 192, height * 208, QImage.Format.Format_RGBA8888)
    atlas.fill(QColor(0, 0, 0, 0))
    for action in actions:
        for column in range(action.spec.frame_count):
            atlas.setPixelColor(
                column * 192 + 5, action.spec.row * 208 + 5, QColor(255, 255, 255, 255)
            )
    directory = TemporaryDirectory()
    root = Path(directory.name)
    atlas_path = root / "fixture.webp"
    assert atlas.save(str(atlas_path), "WEBP")
    definition = PetDefinition(
        pet_id="runtime-fixture",
        display_name="Runtime fixture",
        description="",
        manifest_path=root / "pet.json",
        is_bundled=False,
        icon_frame=(0, 0),
        actions=actions,
        atlases=(PetAtlasDefinition("fixture", atlas_path, 192, 208),),
        forms=(default_form, *forms),
        default_form=default_form.key,
        transformations=transformations,
        icon_atlas="fixture",
    )
    catalog = AnimationCatalog.load_definition(definition)
    catalog._fixture_directory = directory
    return catalog


def _dynamic_catalog():
    dash = _action(
        "dashRight", "遁光向右", 3, 8, 90, weight=1,
        role=ActionRole.BURST_MOVE, direction=1, cooldown_ms=45_000,
        min_distance=280, travel_start_frame=3, travel_end_frame=6,
        travel_distance_ratio=0.5, max_vertical_ratio=0.1,
    )
    return _fixture_catalog(
        (*_base_actions(), _action("hello", "问候", 2, 4, 140, weight=3),
         dash, _mirror(dash, "dashLeft", "遁光向左"))
    )


def _grouped_catalog():
    return _fixture_catalog(
        (
            *_base_actions(),
            _action("daily", "日常", 2, 4, 140, weight=1),
            _action("spellA", "术法甲", 3, 4, 140, weight=100, autoplay_group="spell"),
            _action("spellB", "术法乙", 4, 4, 140, weight=100, autoplay_group="spell"),
        )
    )


def _progressive_catalog(**timing):
    actions = (
        *_base_actions(),
        _action("hello", "问候", 2, 3, 100, weight=10),
        _action("rooftopEnter", "月下屋檐", 3, 3, 100, weight=5, cooldown_ms=90_000),
        _action("rooftopIdle", "屋檐静坐", 4, 3, 100, show_in_menu=False),
        _action("rooftopMoon", "仰望月色", 5, 3, 100, show_in_menu=False),
        _action("rooftopExit", "离开屋檐", 6, 3, 100, show_in_menu=False),
    )
    rooftop = PetFormDefinition(
        "moonlitRooftop", "月下屋檐", "rooftopIdle", None, None, None, "rooftopIdle", (),
    )
    default_timing = dict(
        min_duration_ms=30_000,
        ramp_duration_ms=30_000,
        max_duration_ms=90_000,
        exit_chance_after_min=5,
        exit_chance_after_ramp=25,
    )
    transformation = PetTransformationDefinition(
        "moonlitRooftop",
        "月下屋檐",
        "default",
        rooftop.key,
        "rooftopEnter",
        (PetStateActionChoice("rooftopIdle", 70), PetStateActionChoice("rooftopMoon", 30)),
        "rooftopExit",
        show_in_menu=False,
        avoid_resident_repeat=True,
        **(default_timing | timing),
    )
    return _fixture_catalog(actions, forms=(rooftop,), transformations=(transformation,))


def _install_test_pet(user_root: Path, pet_id: str, display_name: str) -> Path:
    directory = user_root / pet_id
    directory.mkdir(parents=True)
    manifest = json.loads(
        (resource_root() / "pets" / "shiyi" / "pet.json").read_text(encoding="utf-8")
    )
    manifest.update({"id": pet_id, "displayName": display_name})
    (directory / "pet.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    for atlas in manifest["atlases"].values():
        relative_path = atlas["path"]
        shutil.copyfile(resource_root() / "pets" / "shiyi" / relative_path, directory / relative_path)
    return directory


def _controller(
    qapp,
    *,
    settings=AppSettings(),
    hook_factory=None,
    tray_factory=None,
    window_factory=PetWindow,
    qa_window=False,
    pet_registry=None,
    open_pet_directory=None,
    catalog_factory=None,
    rng=None,
):
    store = MemorySettingsStore(settings)
    startup = FakeStartup()
    hooks = []
    trays = []
    pet_registry = pet_registry or PetRegistry(resource_root() / "pets", None)

    if hook_factory is None:
        def hook_factory(hit_test, *, enabled=True):
            hook = FakeHook(hit_test, enabled=enabled)
            hooks.append(hook)
            return hook

    if tray_factory is None:
        def tray_factory(window, menu):
            tray = FakeTray(window, menu)
            trays.append(tray)
            return tray

    controller = DesktopPetApplication(
        qapp,
        settings_store=store,
        startup_manager=startup,
        catalog_factory=catalog_factory,
        hook_factory=hook_factory,
        tray_factory=tray_factory,
        random=rng or Random(0),
        window_factory=window_factory,
        qa_window=qa_window,
        pet_registry=pet_registry,
        open_pet_directory=open_pet_directory or (lambda path: True),
    )
    return controller, store, startup, hooks, trays


class _StaticPetRegistry:
    def __init__(self, *pets):
        self._snapshot = PetRegistrySnapshot(tuple(pets), ())
        self.user_root = None

    def refresh(self):
        return self._snapshot
