import shutil
import threading

from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet import _animation_atlas, app as app_module
from shiyi_desktop_pet.async_preloader import AsyncAtlasPreloader, PreloadCancelled
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings

from app_support import FakeHook, FakeStartup, FakeTray, _controller, _install_test_pet
from pack_support import dynamic_atlas, dynamic_manifest, write_manifest


def test_detached_preload_reports_drain_without_publishing_stale_result(qtbot):
    preloader = AsyncAtlasPreloader()
    started = threading.Event()
    release = threading.Event()
    delivered = []
    preloader.preloadFinished.connect(lambda gen, payload, error: delivered.append((gen, payload, error)))

    def decode():
        started.set()
        release.wait(5)

    try:
        stale = preloader.request(decode, "stale")
        assert started.wait(2)
        drained = preloader.detach()
        assert drained is not None and not drained.is_set()
        current = preloader.request(lambda: None, "current")
        release.set()
        qtbot.waitUntil(lambda: (current, "current", None) in delivered)
        assert drained.is_set()
        assert len(delivered) == 2
        assert any(gen == stale and item == "stale" and isinstance(error, PreloadCancelled)
                   for gen, item, error in delivered)
    finally:
        release.set()
        preloader.shutdown()


def test_default_startup_warms_missing_previews_only_after_show(qapp, qtbot, monkeypatch, tmp_path):
    resources = tmp_path / "resources"
    monkeypatch.setattr(app_module, "resource_root", lambda: resources)
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    atlas = dynamic_atlas()
    for pet_id in ("first", "second"):
        pack = write_manifest(resources / "pets", dynamic_manifest(pet_id))
        assert atlas.save(str(pack / "spritesheet.webp"), "WEBP")
    decoded = []
    decode = _animation_atlas._decode_atlas_image

    def record_decode(atlas, dimensions):
        decoded.append((atlas.path.parent.name, threading.get_ident()))
        return decode(atlas, dimensions)

    monkeypatch.setattr(_animation_atlas, "_decode_atlas_image", record_decode)
    gui_thread = threading.get_ident()
    for cold in (True, False):
        decoded.clear()
        app = app_module.DesktopPetApplication(
            qapp, initial_pet_id="second", settings_store=app_module._default_settings_store(),
            startup_manager=FakeStartup(), hook_factory=FakeHook, tray_factory=FakeTray,
        )
        try:
            previews = app._pet_snapshot.previews
            assert decoded == [("second", gui_thread)]
            assert (previews.get("first") is None) == cold
            assert not app._preview_warmup.isActive()
            app._preview_warmup.setInterval(1)
            app.start(startup=True)
            assert app.window.isVisible() and decoded == [("second", gui_thread)]
            qtbot.waitUntil(lambda: not app._preview_warmup.isActive())
            assert previews.get("first") is not None
            assert [pet_id for pet_id, _ in decoded] == (["second", "first"] if cold else ["second"])
            if cold:
                assert decoded[-1][1] != gui_thread
        finally:
            app.shutdown()


def test_pet_switch_is_immediate_and_persisted(qapp):
    controller, store, _, _, trays = _controller(qapp)
    original = controller.window.current_frame.image
    initial_icon, initial_name = trays[0].companion_icons[-1]
    assert initial_name == "十一"
    assert initial_icon == controller.catalog.icon_image()
    assert "抬爪招呼" in controller.menu_controller.flattened_labels()
    assert "挥手问候" not in controller.menu_controller.flattened_labels()

    controller.dispatch_menu(MenuCommand("pet", "ziling"))

    assert controller.settings.pet_id == "ziling"
    assert controller.catalog.pet_id == "ziling"
    assert controller.window.current_frame.image != original
    assert store.saved[-1].pet_id == "ziling"
    ziling_icon, ziling_name = trays[0].companion_icons[-1]
    assert ziling_name == "紫灵"
    assert ziling_icon == controller.catalog.icon_image()
    assert ziling_icon != initial_icon
    assert "抬爪招呼" not in controller.menu_controller.flattened_labels()
    assert "拱手稽首" in controller.menu_controller.flattened_labels()

    controller.dispatch_menu(MenuCommand("pet", "shiyi"))
    assert controller.settings.pet_id == "shiyi"
    assert controller.catalog.pet_id == "shiyi"
    controller.shutdown()


def test_pet_switch_restores_preview_anchor_before_staging(qapp, monkeypatch):
    controller, store, *_ = _controller(qapp)
    try:
        original = controller.window.geometry()
        stage = controller._stage_pet_window

        def stage_after_preview(pet, settings, **kwargs):
            assert controller._preview_scale_percent is None
            assert controller.window.scale_percent == settings.scale_percent == 100
            assert controller.window.geometry() == original
            return stage(pet, settings, **kwargs)

        monkeypatch.setattr(controller, "_stage_pet_window", stage_after_preview)
        controller.preview_scale(300)
        assert controller.window.geometry() != original
        controller.dispatch_menu(MenuCommand("pet", "ziling"))
        assert controller.window.scale_percent == store.saved[-1].scale_percent == 100
        assert store.saved[-1].pet_id == "ziling"
    finally:
        controller.shutdown()


def test_dynamic_pet_pack_refresh_switch_and_open_directory(tmp_path, qapp):
    user_root = tmp_path / "pets"
    opened = []
    registry = PetRegistry(
        resource_root() / "pets",
        user_root,
        validator=AnimationCatalog.load_definition,
    )
    controller, store, _, _, trays = _controller(
        qapp,
        pet_registry=registry,
        open_pet_directory=lambda path: opened.append(path) or True,
    )
    bundled_choices = (
        ("nangongwan", "南宫婉Q版"),
        ("shiyi", "十一"),
        ("songyu", "宋玉"),
        ("ziling", "紫灵"),
    )
    assert controller.pet_choices == bundled_choices

    _install_test_pet(user_root, "newpet", "新宠物")
    controller.dispatch_menu(MenuCommand("refresh_pets"))

    assert controller.pet_choices == (*bundled_choices, ("newpet", "新宠物"))
    assert trays[0].messages[-1][0] == "桌面灵伴"
    controller.dispatch_menu(MenuCommand("pet", "newpet"))
    assert controller.catalog.pet_id == "newpet"
    assert controller.settings.pet_id == "newpet"
    assert store.saved[-1].pet_id == "newpet"

    controller.dispatch_menu(MenuCommand("open_pets_directory"))
    assert opened == [user_root]

    shutil.rmtree(user_root / "newpet")
    controller.dispatch_menu(MenuCommand("refresh_pets"))
    assert controller.settings.pet_id == "shiyi"
    assert controller.catalog.pet_id == "shiyi"
    assert store.saved[-1].pet_id == "shiyi"
    controller.shutdown()


def test_missing_saved_pet_falls_back_to_default_and_is_persisted(qapp):
    controller, store, _, _, _ = _controller(
        qapp, settings=AppSettings(pet_id="missing_pet")
    )

    assert controller.settings.pet_id == "shiyi"
    assert controller.catalog.pet_id == "shiyi"
    assert store.saved[-1].pet_id == "shiyi"
    controller.shutdown()


def test_single_and_multi_form_pets_use_the_same_runtime(qapp):
    controller, *_ = _controller(qapp)
    try:
        first_runtime = controller.multiform
        assert first_runtime.current_form == controller.catalog.default_form
        assert not first_runtime.busy
        assert not controller.form_autoplay.candidates

        controller.dispatch_menu(MenuCommand("pet", "nangongwan"))
        assert type(controller.multiform) is type(first_runtime)
        assert controller.multiform is not first_runtime
        controller.trigger_action("moonlitChestnut")
        assert controller.multiform.busy
        assert controller.multiform.current_transformation.key == "moonlitRooftop"
    finally:
        controller.shutdown()
