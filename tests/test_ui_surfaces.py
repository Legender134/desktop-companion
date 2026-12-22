from dataclasses import replace
import gc
import json
from pathlib import Path
from threading import Event
import weakref

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, QSize, Qt, QTimer
from PySide6.QtGui import QEnterEvent, QImageReader, QMouseEvent
from PySide6.QtWidgets import QAbstractButton, QLabel, QProgressBar, QWidget

from app_support import _controller
from shiyi_desktop_pet import _animation_atlas, pet_store_service
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.hd_pack_service import HdPackEntry, HdPackTaskState, _RECEIPT_NAME
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.modular_pack_service import AddonPackEntry, MusicPackEntry
from shiyi_desktop_pet.pet_registry import PetLoadIssue, PetRegistry
from shiyi_desktop_pet.pet_store_service import CloudPackVariant, CloudPetEntry, PetStoreTaskState
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.ui.gaze_compass import GazeCompassWidget
from shiyi_desktop_pet.ui.slim_tray_menu import SlimTrayMenu
from shiyi_desktop_pet.ui.theme import platform_hints
from shiyi_desktop_pet.ui.widgets import SpiritPillButton
from shiyi_desktop_pet.update_service import ReleaseManifest


class PublishedRegistry:
    """Tests share immutable pack metadata, but each controller has its own live catalog."""
    user_root = None

    def __init__(self, snapshot):
        self.snapshot = snapshot

    def refresh(self):
        return self.snapshot


@pytest.fixture(scope="module")
def library(qapp):
    return PetRegistry(resource_root() / "pets", None, validator=AnimationCatalog.load_definition).refresh()


@pytest.fixture
def make_app(qapp, qtbot, library, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    controllers = []

    def build(pet="shiyi", *, snapshot=library, **preferences):
        controller, *_ = _controller(qapp, settings=AppSettings(pet_id=pet, **preferences),
                                      pet_registry=PublishedRegistry(snapshot))
        controllers.append(controller)
        return controller

    yield build
    for controller in controllers:
        controller.shutdown()
        controller.window.close()
    collect_qt(qapp)


def collect_qt(qapp):
    qapp.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    gc.collect()


def quick(c):
    c.window.menu_requested.emit(c.window.body_global_rect().center().toPoint())
    assert c.ui.popover.isVisible()
    return c.ui.popover


@pytest.mark.parametrize("failure", ["mkdir", "open", None])
def test_ui_r05_open_updates_folder_is_recoverable(make_app, tmp_path, monkeypatch, qapp, failure):
    from PySide6.QtGui import QDesktopServices

    app = make_app()
    app._auto_check_updates = False
    page = app.ui.open_hub("updates_feedback").page
    app.updater.updates_dir = directory = tmp_path / "updates"
    cached = tmp_path / "local-install-fixture.exe"
    cached.write_bytes(b"MZ-test")
    app.updater._on_check_finished(True, ReleaseManifest("99.0.0"), cached, "", False)
    page.hub.scroll.ensureWidgetVisible(page.open_folder_btn)
    qapp.processEvents()
    assert page.open_folder_btn.isVisible() and page.open_folder_btn.isEnabled()
    viewport = page.hub.scroll.viewport()
    assert viewport.rect().contains(page.open_folder_btn.mapTo(viewport, page.open_folder_btn.rect().center()))
    opened = []

    def open_url(url):
        opened.append(Path(url.toLocalFile()))
        return failure != "open"

    mkdir = Path.mkdir

    def create(path, *args, **kwargs):
        if path == directory and failure == "mkdir":
            raise PermissionError("private path")
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", create)
    monkeypatch.setattr(QDesktopServices, "openUrl", open_url)
    page.open_folder_btn.click()
    page.sync()
    assert opened == ([] if failure == "mkdir" else [directory])
    assert page.folder_error.isVisible() == bool(failure)
    if failure:
        assert "无法打开更新目录" in page.folder_error.text()
        failure = None
        page.open_folder_btn.click()
        assert opened[-1] == directory and page.folder_error.isHidden()
    assert directory.is_dir()


def test_popover_rebind_cancels_scale_and_routes_to_clicked_instance(make_app):
    from shiyi_desktop_pet.ui.widgets import ScaleControl

    app = make_app(ai_enabled=True)
    first = app.primary_instance
    second = app.spawn_pet("songyu")
    first.window.show()
    second.window.show()
    original = first.scale_percent
    pop = quick(app)
    pop.findChild(ScaleControl)._on_slider_moved(225)
    assert first.window.scale_percent == 225
    second.window.menu_requested.emit(second.window.body_global_rect().center().toPoint())
    pop = app.ui.popover
    assert pop.state.instance is second and first.window.scale_percent == original
    pop.findChild(ScaleControl).spinbox.setValue(150)
    assert second.scale_percent == 150 and first.scale_percent == original
    button(pop, "chat").click()
    assert app.ui.chat_input.state.instance is second
    app.ui.close_chat_input()
    app.ui.open_popover(second.instance_id, QPoint())
    button(app.ui.popover, "dismissPet").click()
    assert tuple(app.instances.values()) == (first,)


def test_gallery_instances_tray_and_empty_desktop(make_app, qtbot):
    from PySide6.QtWidgets import QComboBox, QSystemTrayIcon
    from shiyi_desktop_pet.tray_controller import TrayController

    app = make_app()
    first = app.primary_instance
    hub = app.ui.open_hub("gallery", instance_id=first.instance_id)
    hub.browse("songyu")
    assert hub.state.instance is first
    button(hub.page, "summonPet").click()
    second, = app.instance_router.by_pet_id("songyu")
    first.window.show()
    second.window.hide()
    button(hub.page, "focusPet").click()
    assert second.window.isVisible() and hub.state.instance is second
    assert hub.rail.findChild(QComboBox, "hubInstancePicker").currentData() == second.instance_id
    hub.show_page("actions")
    assert hub.page.state.instance is second
    hub.show_page("full_settings")
    assert hub.page.target_id == second.pet_id
    hub.page.choose_target(first.pet_id)
    assert hub.state.instance is first and app.primary_instance is first
    hub.show_page("chat")
    assert hub.nav["chat"].text() == "AI 对话"
    assert app.ui.open_hub(instance_id=second.instance_id) is hub
    assert hub.browsing_pet_id == "songyu"
    menu = SlimTrayMenu(app.ui)
    tray = TrayController(None, None, menu=menu, on_activate=app.activate)
    menu.aboutToShow.emit()
    entries = menu.desktop_menu.actions()
    assert [a.menu().objectName() for a in entries[:2]] == [first.instance_id, second.instance_id]
    entries[0].menu().actions()[1].trigger()
    assert not first.window.isVisible() and second.window.isVisible()
    next(a for a in entries if a.text() == "全部隐藏").trigger()
    assert not second.window.isVisible()
    tray._activated(QSystemTrayIcon.ActivationReason.DoubleClick)
    assert second.window.isVisible() and not first.window.isVisible()
    next(a for a in entries if a.text() == "全部显示").trigger()
    assert first.window.isVisible()
    menu.aboutToHide.emit()
    hub.browse("songyu")
    button(hub.page, "dismissPet").click()
    assert first.instance_id in app.instances and second.instance_id not in app.instances
    hub.browse(first.pet_id)
    button(hub.page, "dismissPet").click()
    assert not app.instances
    assert app.tray.companion_icons[-1][1] == ""
    tray._activated(QSystemTrayIcon.ActivationReason.DoubleClick)
    hub = app.ui.hub
    assert hub.isVisible() and hub.page_key == "gallery"
    hub.show_page("actions")
    assert any("召唤到桌面后可用" in item.text() for item in hub.page.findChildren(QLabel))
    hub.show_page("full_settings")
    assert hub.page.target_id and hub.page.action_rows
    assert app.ui.open_hub("about") is hub and hub.page_key == "updates_feedback"
    assert hub.page.about_card.isVisible()
    hub.show_page("display")
    button(hub.page, "ui_theme_dark").click()
    assert app.settings.ui_theme == "dark"
    assert button(hub.page, "restoreWallpaper").isEnabled()
    hub.browse("shiyi")
    button(hub.page, "usePet").click()
    assert app.primary_instance.pet_id == "shiyi"


def test_scale_hint_tracks_target_screen_preview_dpr_and_tier(make_app, monkeypatch):
    from PySide6.QtCore import QObject, QRect, Signal
    from shiyi_desktop_pet.ui.widgets import ScaleControl

    class Screen(QObject):
        geometryChanged = Signal(QRect)

        def __init__(self, width, height, dpr):
            super().__init__()
            self.rect = QRect(0, 0, width, height)
            self.dpr = dpr

        def geometry(self):
            return self.rect

        def devicePixelRatio(self):
            return self.dpr

    app = make_app()
    instance = app.primary_instance
    hub = app.ui.open_hub("display")
    scale = hub.page.findChild(ScaleControl)
    screen = Screen(1920, 1080, 2)
    monkeypatch.setattr(instance.window, "screen", lambda: screen)
    monkeypatch.setattr(instance.catalog, "pack_tier", "hd")
    scale._on_slider_moved(199)
    assert scale.quality_hint.isHidden()
    scale._on_slider_moved(200)
    assert not scale.quality_hint.isHidden()
    screen.dpr = 1
    QCoreApplication.sendEvent(instance.window, QEvent(QEvent.Type.DevicePixelRatioChange))
    assert scale.quality_hint.isHidden()
    screen = Screen(2160, 3840, 1)
    QCoreApplication.sendEvent(instance.window, QEvent(QEvent.Type.ScreenChangeInternal))
    assert not scale.quality_hint.isHidden()
    instance.catalog.pack_tier = "uhd"
    instance.contextCommitted.emit(instance.instance_id, instance.pet_id, instance.stable_form_id, instance.generation)
    assert scale.quality_hint.isHidden()
    instance.catalog.pack_tier = "hd"
    screen.geometryChanged.emit(screen.rect)
    assert not scale.quality_hint.isHidden()
    scale._cancel_preview()
    assert scale.quality_hint.isHidden() and instance.window.scale_percent == instance.scale_percent == 100


def test_wallpaper_controls_bind_to_live_form_and_transfer_owner(make_app, monkeypatch, tmp_path, qtbot):
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QFileDialog

    app = make_app()
    second = app.spawn_pet("songyu")
    hub = app.ui.open_hub("display", instance_id=second.instance_id)
    assert not app.settings.wallpaper_sync_enabled
    image_path = tmp_path / "local.png"
    picture = QImage(4, 4, QImage.Format.Format_RGB32)
    picture.fill(Qt.GlobalColor.blue)
    assert picture.save(str(image_path))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(image_path), ""))
    button(hub.page, "bindWallpaper_form").click()
    key = f"{second.pet_id}:{second.stable_form_id}"
    qtbot.waitUntil(lambda: app.settings.wallpaper_bindings.get(key) == str(image_path))
    button(hub.page, "wallpaper_restore_on_exit").click()
    assert app.settings.wallpaper_restore_on_exit
    button(hub.page, "wallpaper_sync_enabled").click()
    assert app.settings.wallpaper_sync_enabled
    app.ui.open_popover(second.instance_id, QPoint())
    button(app.ui.popover, "wallpaperOwner").click()
    assert app.settings.wallpaper_owner_instance_id == second.instance_id
    assert button(app.ui.popover.scroll.widget(), "wallpaperOwner").isChecked()
    app.ui.close_popover()
    restored = []
    monkeypatch.setattr(app.wallpaper_sync, "restore", lambda: restored.append(True))
    button(hub.page, "restoreWallpaper").click()
    assert restored == [True]
    button(hub.page, "wallpaper_sync_enabled").click()
    assert not app.settings.wallpaper_sync_enabled


def button(root, name):
    item = root.findChild(QAbstractButton, name)
    assert item is not None, name
    return item


def click(root, name, qtbot):
    qtbot.mouseClick(button(root, name), Qt.MouseButton.LeftButton)


def test_registry_stages_all_previews_without_a_second_atlas_decode(qapp, monkeypatch):
    calls = []
    original = _animation_atlas._decode_atlas_image

    def record(atlas, dimensions):
        calls.append((atlas.path.parent.name, atlas.path.name))
        return original(atlas, dimensions)

    monkeypatch.setattr(_animation_atlas, "_decode_atlas_image", record)
    registry = PetRegistry(resource_root() / "pets", None, validator=AnimationCatalog.load_definition)
    staged, selected = registry.refresh_with_selected(("songyu",), publish=False)
    assert selected.pet_id == "songyu"
    assert sorted(calls) == [
        ("nangongwan", "spritesheet.webp"),
        ("shiyi", "spritesheet.webp"),
        ("songyu", "spritesheet.webp"),
        ("ziling", "spritesheet.webp"),
    ]
    assert registry.snapshot.previews.byte_count == 0
    registry.publish_snapshot(staged)
    store = registry.snapshot.previews
    assert 0 < store.byte_count < 500_000
    for pet in staged.pets:
        preview = store.get(pet.pet_id)
        assert not preview.figure.isNull() and not preview.avatar.isNull()
        assert preview.avatar.width() <= 72 and preview.avatar.height() <= 72
        assert preview.figure.width() * preview.figure.height() <= 26_000


def test_open_browse_reopen_reads_only_thumbnails_and_destroys_windows(make_app, qapp, qtbot, monkeypatch):
    c = make_app()
    ui = c.ui
    fetches = []

    def fetch_catalog(kind):
        fetches.append(kind)
        return ()

    monkeypatch.setattr(c, "_auto_check_updates", True)
    monkeypatch.setattr(c.hd_packs, "_fetch_catalog", lambda _url: fetch_catalog("hd"))
    monkeypatch.setattr(pet_store_service, "fetch_pet_store_catalog", lambda _url: fetch_catalog("store"))
    assert ui.hub is ui.popover is c._body_menu is None
    assert not ui.findChildren(QTimer)
    def forbidden(*args):
        pytest.fail("a UI preview tried to decode an atlas")
    monkeypatch.setattr(AnimationCatalog, "__init__", forbidden)
    monkeypatch.setattr(AnimationCatalog, "icon_image", forbidden)
    monkeypatch.setattr(QImageReader, "read", forbidden)
    monkeypatch.setattr(_animation_atlas, "_decode_atlas_image", forbidden)
    pop = quick(c)
    hub = ui.open_hub()
    assert not pop.isVisible()
    assert hub is ui.open_hub()
    qtbot.waitUntil(lambda: c.pet_store.catalog_loaded and c.hd_packs.catalog_loaded)
    assert hub.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    assert hub.minimumSize() == QSize(700, 480) and hub.size() == QSize(860, 580)
    for pet in c._pet_snapshot.pets:
        click(hub.page, "pet_"+pet.pet_id, qtbot)
        assert hub.page.findChild(QLabel, "biography").text() == pet.description
        assert c.catalog.pet_id == "shiyi"
    for page in ("actions", "behavior", "display", "gallery"):
        click(hub, "nav_"+page, qtbot)
        assert hub.page_key == page
    hub_ref = weakref.ref(hub)
    hub.close()
    collect_qt(qapp)
    assert ui.hub is ui.popover is None
    assert not shiboken6.isValid(hub) and not shiboken6.isValid(pop)
    del hub
    gc.collect()
    assert hub_ref() is None
    assert not ui.findChildren(QTimer)
    assert ui.open_hub().isVisible()
    assert not c.pet_store.catalog_loading and not c.hd_packs.catalog_loading
    assert sorted(fetches) == ["hd", "store"]


@pytest.mark.parametrize("pet,forms,sound,gaze", [
    ("songyu", 2, True, False), ("shiyi", 0, False, True),
    ("nangongwan", 1, False, True), ("ziling", 4, True, False),
])
def test_quick_controls_are_scoped_to_each_pack(make_app, qtbot, pet, forms, sound, gaze):
    c = make_app(pet)
    p = quick(c)
    def names():
        return [b.objectName() for b in p.scroll.widget().findChildren(QAbstractButton)]
    assert sum(k.startswith("transformation_") for k in names()) == forms
    assert not any(k.startswith("sequence_") for k in names())
    assert ("sound" in names(), "gaze" in names()) == (sound, gaze)
    assert "quit" not in names()
    assert len([n for n in names() if n.startswith("act_")]) <= 6
    if pet == "nangongwan":
        click(p, "more_actions", qtbot)
        assert len([n for n in names() if n.startswith("act_")]) > 6
        click(p, "more_actions", qtbot)
    assert sum(n.startswith("move_") for n in names()) == (3 if pet == "shiyi" else 5)
    if forms:
        click(p, "form_lock", qtbot)
        assert not c.settings.auto_form_switch_enabled and p.isVisible()


def test_opening_release_is_consumed_before_target_even_if_delivered_to_pet(make_app, qtbot, qapp):
    c = make_app()
    p = quick(c)
    release = QMouseEvent(QEvent.Type.MouseButtonRelease, QPointF(3, 3), QPointF(200, 120),
                          Qt.MouseButton.RightButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
    release.ignore()
    qapp.sendEvent(c.window, release)
    assert release.isAccepted() and not p._first_release and p.isVisible()
    original = c.settings.scale_percent
    from PySide6.QtWidgets import QSlider, QSpinBox
    slider = p.scroll.widget().findChild(QSlider, "scaleSlider")
    spin = p.scroll.widget().findChild(QSpinBox, "scaleSpinBox")
    assert slider is not None and spin is not None
    spin.setValue(150)
    click(p, "act_waving", qtbot)
    click(p, "wander", qtbot)
    assert original == 100 and c.settings.scale_percent == 150 and c.settings.wander_enabled
    assert p is c.ui.popover and p.isVisible()
    assert spin.value() == 150
    c.preview_scale(225)
    assert c.window.scale_percent == 225 and c.settings.scale_percent == 150
    spin.setValue(275)
    assert c.settings.scale_percent == 275 and c.window.scale_percent == 275
    assert c.current_action == "waving"
    qtbot.keyClick(p, Qt.Key.Key_Escape)
    assert c.ui.popover is None


def test_hint_changes_without_delay_and_details_persist(make_app, qtbot, qapp):
    c = make_app("songyu")
    p = quick(c)
    act = button(p, "act_blowTea")
    qapp.processEvents()
    center = act.rect().center()
    qapp.sendEvent(act, QEnterEvent(
        QPointF(center), QPointF(act.mapTo(p, center)), QPointF(act.mapToGlobal(center)),
    ))
    assert "端盏吹茶" in p.whisper.summary.text()
    # Focus-in is also immediate, including for a keyboard-only user.
    act.setFocus(Qt.FocusReason.TabFocusReason)
    assert "端盏吹茶" in p.whisper.summary.text()
    click(p, "details", qtbot)
    assert c.settings_store.saved[-1].menu_details_enabled
    assert p.whisper.details_area.isVisible()
    act = button(p.scroll.widget(), "act_blowTea")
    qapp.sendEvent(act, QEvent(QEvent.Type.FocusIn))
    assert all(word in p.whisper.technical.text() for word in ("帧", "秒", "音量"))
    p.close()
    assert quick(c).whisper.expanded


@pytest.mark.parametrize("dismiss", ["outside", "drag", "deactivate"])
def test_popover_dismissal(make_app, qtbot, qapp, dismiss):
    c = make_app()
    p = quick(c)
    if dismiss == "outside":
        other = QWidget()
        qtbot.addWidget(other)
        qtbot.mousePress(other, Qt.MouseButton.LeftButton)
    elif dismiss == "drag":
        c.window.drag_started.emit()
    else:
        qapp.sendEvent(p, QEvent(QEvent.Type.WindowDeactivate))
    assert c.ui.popover is None


def test_pet_switch_keeps_old_selection_on_failure_and_blocks_reentry(make_app, qtbot, monkeypatch):
    c = make_app()
    p = quick(c)
    attempts = []
    def failing(definition):
        attempts.append(definition.pet_id)
        c.ui.run(MenuCommand("pet", definition.pet_id))
        raise OSError("预览测试：文件占用")
    monkeypatch.setattr(c, "_catalog_loader", failing)
    click(p, "pet_songyu", qtbot)
    assert attempts == ["songyu"]
    assert c.catalog.pet_id == "shiyi"
    assert button(p.scroll.widget(), "pet_shiyi").isChecked()
    assert not button(p.scroll.widget(), "pet_songyu").isChecked()
    assert "文件占用" in p.whisper.summary.text()


def test_gallery_use_button_commits_then_marks_active_and_diagnostics_expand(make_app, library, qtbot):
    issue = PetLoadIssue(Path("broken"), "invalid manifest")
    c = make_app(snapshot=replace(library, issues=(issue,)))
    hub = c.ui.open_hub()
    click(hub.page, "pet_ziling", qtbot)
    assert c.catalog.pet_id == "shiyi" and hub.browsing == "ziling"
    click(hub.page, "usePet", qtbot)
    assert c.catalog.pet_id == "ziling"
    assert hub.page.findChild(QAbstractButton, "usePet") is None
    assert hub.page.findChild(QLabel, "exhibitStatusBadge").text() == "当前控制中"
    click(hub.page, "issues", qtbot)
    assert any("broken" in line.text() and "invalid manifest" in line.text()
               for line in hub.page.findChildren(QLabel))


def _local_pack_directory(root, pet_id):
    directory = root / pet_id
    directory.mkdir(parents=True)
    (directory / "pet.json").write_text("{}", encoding="utf-8")
    return directory


def _record_pack_receipt(directory, variant):
    (directory / _RECEIPT_NAME).write_text(
        json.dumps({"sha256": variant.sha256, "size_bytes": variant.size_bytes}), encoding="utf-8",
    )


def test_ui_r26_resource_and_software_percentages_update_in_place(make_app, qapp):
    app = make_app(ui_theme="light")
    app._auto_check_updates = False
    store = app.pet_store
    pid = "ziling"
    store.catalog = (CloudPetEntry(pid, "紫灵", variants={"uhd": CloudPackVariant("uhd")}),)
    store._cancels[pid] = Event()
    store.tasks[pid] = PetStoreTaskState(phase="downloading", tier="uhd")
    page = app.ui.open_hub("updates_feedback").page
    updater = app.updater
    updater._set_snapshot(replace(updater.snapshot, phase="downloading", release=ReleaseManifest("99.0.0")))
    bars = {}
    for name in ("uhdPackProgress_ziling", "downloadProgress"):
        bar = page.findChild(QProgressBar, name)
        percent = page.findChild(QLabel, name + "Percent")
        assert not bar.isTextVisible() and bar.minimum() == bar.maximum() == 0
        assert percent.isHidden() and not percent.text()
        bars[name] = bar, percent
    for value in (25, 50, 75, 100):
        total = 2**36
        done = total * value // 100
        store._on_task_progress(pid, done, total)
        updater._set_snapshot(replace(updater.snapshot, bytes_downloaded=done, bytes_total=total))
        if value == 50:
            app.dispatch_menu(MenuCommand("ui_theme", "dark"))
        if value == 75:
            app.hd_packs._catalog_loading = True
            app.hd_packs.stateChanged.emit()
            app.hd_packs._on_catalog_finished(False, None, "模拟列表刷新失败", True)
        qapp.processEvents()
        for name, (bar, percent) in bars.items():
            assert page.findChild(QProgressBar, name) is bar
            assert page.findChild(QLabel, name + "Percent") is percent
            assert bar.value() == value and (bar.minimum(), bar.maximum()) == (0, 100)
            assert percent.isVisible() and percent.text() == f"{value}%"
            assert not percent.geometry().intersects(bar.geometry())
    updater._set_snapshot(replace(updater.snapshot, bytes_total=None))
    store._on_task_phase(pid, "extracting")
    for name in bars:
        bar = page.findChild(QProgressBar, name)
        percent = page.findChild(QLabel, name + "Percent")
        assert bar.minimum() == bar.maximum() == 0
        assert not bar.isTextVisible() and percent.isHidden() and not percent.text()
    updater._downloading = True
    updater._set_snapshot(replace(updater.snapshot, update_mode="delta"))
    updater._on_download_progress(0, 0)
    assert page.update_message.isVisible() and "校验增量" in page.update_message.text()
    updater._on_download_fallback(updater.snapshot.release)
    assert page.update_message.isVisible() and "完整安装包" in page.update_message.text()


@pytest.fixture(params=["addon", "music"])
def modular_download(request, make_app, monkeypatch):
    app = make_app("ziling")
    app._auto_check_updates = False
    kind = request.param
    if kind == "addon":
        ctrl = app.addon_packs
        original = AddonPackEntry("ziling", "current", "扩展包", "ultimate", "1.0.0", "",
                                  "addon.zip", "https://example.invalid/addon.zip", "a" * 64, 1000)
        installed = replace(original, addon_id="installed")
        added = replace(original, addon_id="added")
        key = lambda entry: entry.key
        suffix = lambda entry: f"{entry.pet_id}_{entry.addon_id}"
        monkeypatch.setattr(ctrl, "is_installed", lambda pet_id, addon_id: addon_id == "installed")
        page, page_prefix = "gallery", "galleryAddon"
    else:
        ctrl = app.music_packs
        original = MusicPackEntry("current", "音乐包", "1.0.0", "", 1, "music.zip",
                                  "https://example.invalid/music.zip", "a" * 64, 1000)
        installed = replace(original, pack_id="installed")
        added = replace(original, pack_id="added")
        key = lambda entry: entry.pack_id
        suffix = key
        monkeypatch.setattr(ctrl, "is_installed", lambda pack_id: pack_id == "installed")
        page, page_prefix = "actions", "actionsMusicPack"
    monkeypatch.setattr(ctrl, "has_update", lambda entry: False)
    ctrl._on_catalog_finished(True, (original, installed), "", False)
    ctrl._cancels[key(original)] = Event()
    ctrl._tasks[key(original)] = HdPackTaskState(phase="downloading", bytes_total=1000)
    return app, ctrl, original, installed, added, key, suffix, kind, page, page_prefix


def test_ui_fix_modular_updates_keep_progress_and_unrelated_confirmation(modular_download, qapp):
    app, ctrl, original, installed, added, key, suffix, kind, _, _ = modular_download
    hub = app.ui.open_hub("updates_feedback")
    page = hub.page
    prefix = f"{kind}Pack"
    progress_name = f"{prefix}Progress_{suffix(original)}"
    percent_name = f"{progress_name}Percent"
    remove_name = f"{prefix}Remove_{suffix(installed)}"
    bar = page.findChild(QProgressBar, progress_name)
    percent = page.findChild(QLabel, percent_name)
    assert bar is not None and percent is not None
    remove = button(page, remove_name)
    card = remove.parentWidget()
    remove.click()
    assert remove.text() == "确认删除？"

    ctrl._on_task_progress(key(original), 500, 1000)
    ctrl._on_catalog_finished(True, (added, original, installed), "", False)
    qapp.processEvents()
    assert button(page, f"{prefix}Download_{suffix(added)}").isVisible()
    ctrl._cancels[key(added)] = Event()
    ctrl._tasks[key(added)] = HdPackTaskState(phase="downloading", bytes_total=1000)
    ctrl.stateChanged.emit()
    collect_qt(qapp)
    assert button(page, f"{prefix}Cancel_{suffix(added)}").isVisible()
    assert page.findChild(QProgressBar, progress_name) is bar and bar.value() == 50
    assert page.findChild(QLabel, percent_name) is percent and percent.text() == "50%"
    assert button(page, remove_name) is remove and remove.parentWidget() is card
    assert remove.text() == "确认删除？"

    ctrl._on_task_progress(key(original), 750, 1000)
    assert bar.value() == 75 and percent.text() == "75%"
    ctrl._on_task_phase(key(original), "extracting")
    collect_qt(qapp)
    assert page.findChild(QProgressBar, progress_name) is bar and bar.minimum() == bar.maximum() == 0
    assert page.findChild(QLabel, percent_name) is percent and percent.isHidden()
    assert page.findChild(QAbstractButton, f"{prefix}Cancel_{suffix(original)}") is None
    assert button(page, remove_name) is remove and remove.text() == "确认删除？"


def test_ui_fix_modular_browse_pages_keep_progress_across_catalog_refresh(modular_download, qapp):
    app, ctrl, original, installed, added, key, suffix, _, page_key, prefix = modular_download
    hub = app.ui.open_hub(page_key)
    progress_name = f"{prefix}Progress_{suffix(original)}"
    percent_name = f"{progress_name}Percent"
    bar = hub.page.findChild(QProgressBar, progress_name)
    percent = hub.page.findChild(QLabel, percent_name)
    assert bar is not None and percent is not None
    ctrl._on_task_progress(key(original), 500, 1000)
    assert bar.value() == 50 and percent.text() == "50%"
    previous = hub.page
    unrelated = app.music_packs if page_key == "gallery" else app.addon_packs
    unrelated.stateChanged.emit()
    assert hub.page is previous
    ctrl._on_catalog_finished(True, (added, original, installed), "", False)
    collect_qt(qapp)
    assert hub.page.findChild(QProgressBar, progress_name) is bar and bar.value() == 50
    assert hub.page.findChild(QLabel, percent_name) is percent and percent.text() == "50%"
    cancel = button(hub.page, f"{prefix}Cancel_{suffix(original)}")
    assert cancel.isVisible() and cancel.isEnabled()
    ctrl._on_task_progress(key(original), 750, 1000)
    assert bar.value() == 75 and percent.text() == "75%"


def test_ui_fix_modular_worker_keeps_cancel_after_delisting(modular_download, qtbot, monkeypatch):
    app, ctrl, original, installed, added, key, suffix, kind, _, _ = modular_download
    cancelled = Event()

    def install(*_args, cancel_event, progress_cb, **_kwargs):
        progress_cb(500, 1000)
        if cancel_event.wait(10):
            cancelled.set()
        raise pet_store_service.DownloadCancelledError()

    monkeypatch.setattr(ctrl, "_install_pack", install)
    ctrl._on_catalog_finished(True, (added, original, installed), "", False)
    page = app.ui.open_hub("updates_feedback").page
    prefix, item = f"{kind}Pack", suffix(added)
    button(page, f"{prefix}Download_{item}").click()
    bar = page.findChild(QProgressBar, f"{prefix}Progress_{item}")
    try:
        qtbot.waitUntil(lambda: bar.value() == 50)
        ctrl._on_catalog_finished(True, (installed,), "", False)
        assert page.findChild(QProgressBar, f"{prefix}Progress_{item}") is bar
        button(page, f"{prefix}Cancel_{item}").click()
        qtbot.waitUntil(lambda: ctrl.task_for_key(key(added)).phase == "idle")
        assert cancelled.is_set()
        assert added not in ctrl.all_known_entries()
        assert page.findChild(QProgressBar, f"{prefix}Progress_{item}") is None
    finally:
        if key(added) in ctrl._cancels:
            ctrl._cancels[key(added)].set()


def test_gallery_store_updates_clear_independently_and_updates_page_tracks_hd_progress(
    make_app, library, tmp_path, qapp, qtbot, monkeypatch,
):
    pid = "ziling"
    pets = tuple(replace(pet, is_bundled=False) if pet.pet_id == pid else pet for pet in library.pets)
    app = make_app(pid, snapshot=replace(library, pets=pets))
    store = app.pet_store
    hd = app.hd_packs
    store.user_pets_root = tmp_path / "pets"
    store.hd_root = hd.hd_root = tmp_path / "hd"
    dirs = {
        "standard": _local_pack_directory(store.user_pets_root, pid),
        "hd": _local_pack_directory(store.hd_root, pid),
    }
    variants = {
        "standard": CloudPackVariant("standard", sha256="a" * 64, size_bytes=1024),
        "hd": CloudPackVariant("hd", fps=24, sha256="b" * 64, size_bytes=3072),
    }
    store.catalog = (CloudPetEntry(pid, "紫灵", variants=variants),)
    assert hd.catalog == ()
    hub = app.ui.open_hub()
    assert button(hub.page, "pet_ziling").status == "桌面使用中 · 有新版"
    assert any(tag.text() == "有新版" for tag in hub.page.findChildren(QLabel))
    standard_update = button(hub.page, "galleryStandardUpdate_ziling")
    assert standard_update.text() == "更新轻享" and standard_update.property("role") == ""
    assert "1.0 KB" in standard_update.toolTip()
    hd_update = button(hub.page, "galleryHdUpdate_ziling")
    assert hd_update.text() == "更新原画" and hd_update.property("role") == "primary"
    assert "3.0 KB" in hd_update.toolTip() and "24 FPS" in hd_update.toolTip()
    calls = []

    def begin_update(pet_id, tier):
        calls.append((pet_id, tier))
        store._cancels[pet_id] = Event()
        store.tasks[pet_id] = PetStoreTaskState(phase="downloading", tier=tier)
        store.stateChanged.emit()

    def finish_update(tier):
        _record_pack_receipt(dirs[tier], variants[tier])
        store.tasks.pop(pid)
        store._cancels.pop(pid)
        store.stateChanged.emit()

    monkeypatch.setattr(store, "download_variant", begin_update)
    click(hub.page, "galleryStandardUpdate_ziling", qtbot)
    assert calls == [(pid, "standard")]
    assert hub.page.findChild(QAbstractButton, "galleryStandardUpdate_ziling") is None
    gallery = hub.page
    bar = gallery.findChild(QProgressBar, "galleryHdProgress")
    store._on_task_progress(pid, 2**31, 2**32)
    assert hub.page is gallery and gallery.findChild(QProgressBar, "galleryHdProgress") is bar
    assert bar.value() == 50
    finish_update("standard")
    assert hub.page.findChild(QAbstractButton, "galleryStandardUpdate_ziling") is None
    assert button(hub.page, "galleryHdUpdate_ziling").isVisible()

    # A cloud-only HD update remains available before the legacy catalog arrives.
    click(hub, "nav_updates_feedback", qtbot)
    assert button(hub.page, "updatesHdUpdate_ziling").isVisible()
    click(hub, "nav_gallery", qtbot)
    hd._on_catalog_finished(
        True, (HdPackEntry(pid, "紫灵", sha256=variants["hd"].sha256, size_bytes=3072),), "", True,
    )
    click(hub.page, "galleryHdUpdate_ziling", qtbot)
    assert calls == [(pid, "standard"), (pid, "hd")]
    click(hub, "nav_updates_feedback", qtbot)
    assert hub.page.findChild(QAbstractButton, "updatesHdUpdate_ziling") is None
    updates = hub.page
    bar = updates.findChild(QProgressBar, "hdPackProgress_ziling")
    remove = button(updates, "standardPackRemove_ziling")
    qtbot.mouseClick(remove, Qt.MouseButton.LeftButton)
    assert remove.text() == "确认删除？"
    store._on_task_progress(pid, 3 * 2**30, 2**32)
    assert hub.page is updates and updates.findChild(QProgressBar, "hdPackProgress_ziling") is bar
    assert bar.value() == 75
    app.updater._set_snapshot(replace(
        app.updater.snapshot, phase="downloading", release=ReleaseManifest("99.0.0"),
        bytes_downloaded=512, bytes_total=1024,
    ))
    assert updates.download_progress.value() == 50
    assert updates.findChild(QProgressBar, "hdPackProgress_ziling") is bar
    assert button(updates, "standardPackRemove_ziling") is remove
    assert remove.text() == "确认删除？"
    finish_update("hd")
    collect_qt(qapp)
    assert hub.page.findChild(QAbstractButton, "updatesHdUpdate_ziling") is None
    assert hub.page.findChild(QWidget, "hdPackProgress_ziling") is None
    assert button(hub.page, "hdPackRemove_ziling").isVisible()

    click(hub, "nav_gallery", qtbot)
    assert hub.page.findChild(QAbstractButton, "galleryHdUpdate_ziling") is None
    assert button(hub.page, "pet_ziling").status == "桌面使用中"
    assert not any(tag.text() == "有新版" for tag in hub.page.findChildren(QLabel))


@pytest.mark.parametrize("page,action,text", [
    ("gallery", "galleryHdUpdate_ziling", "更新原画"),
    ("updates_feedback", "updatesHdUpdate_ziling", "更新原画"),
])
def test_legacy_hd_updates_show_and_clear_on_receipt_change(
    make_app, tmp_path, qapp, qtbot, monkeypatch, page, action, text,
):
    pid = "ziling"
    app = make_app(pid)
    hd = app.hd_packs
    app.pet_store.hd_root = hd.hd_root = tmp_path / "hd"
    app.pet_store.user_pets_root = tmp_path / "pets"
    directory = _local_pack_directory(hd.hd_root, pid)
    entry = HdPackEntry(pid, "紫灵", sha256="d" * 64, size_bytes=4096)
    hd._on_catalog_finished(True, (entry,), "", True)
    hub = app.ui.open_hub(page)
    update = button(hub.page, action)
    assert update.text() == text and update.property("role") == "primary"
    assert "4.0 KB" in update.toolTip()
    if page == "updates_feedback":
        assert hub.page.findChild(QLabel, "updatesHdUpdateTag_ziling").text() == "原画有新版"
        assert button(hub.page, "hdPackUseHd_ziling").isVisible()
        assert button(hub.page, "hdPackRemove_ziling").isVisible()
    calls = []

    def finish_update(pet_id):
        calls.append(pet_id)
        _record_pack_receipt(directory, entry)
        hd.stateChanged.emit()

    monkeypatch.setattr(hd, "download_pack", finish_update)
    click(hub.page, action, qtbot)
    collect_qt(qapp)
    assert calls == [pid]
    assert hub.page.findChild(QAbstractButton, action) is None
    assert hub.page.findChild(QLabel, "updatesHdUpdateTag_ziling") is None


@pytest.mark.parametrize("pet,count", [("shiyi", 16), ("nangongwan", 64), ("ziling", 0), ("songyu", 0)])
def test_compass_dispatches_real_atlas_steps_and_releases_gaze(make_app, qtbot, qapp, pet, count):
    c = make_app(pet)
    hub = c.ui.open_hub("actions")
    dial = hub.page.findChild(GazeCompassWidget)
    if not count:
        assert dial is None
        return
    assert len(dial.angles) == count
    center = dial.rect().center()
    qtbot.mousePress(dial, Qt.MouseButton.LeftButton, pos=QPoint(dial.width()-8, center.y()))
    assert c._fixed_look_degrees == 90
    end = QPointF(center.x(), dial.height()-5)
    drag = QMouseEvent(QEvent.Type.MouseMove, end, dial.mapToGlobal(end), Qt.MouseButton.NoButton,
                       Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    qapp.sendEvent(dial, drag)
    qtbot.mouseRelease(dial, Qt.MouseButton.LeftButton, pos=end.toPoint())
    assert c._fixed_look_degrees == 180
    qtbot.keyClick(dial, Qt.Key.Key_Right)
    assert c._fixed_look_degrees == 180 + 360/count
    click(hub.page, "freeLook", qtbot)
    assert c._fixed_look_degrees is None


def test_music_catalog_completion_preserves_the_active_compass(make_app, qtbot, monkeypatch):
    app = make_app("shiyi")
    hub = app.ui.open_hub("actions")
    dial = hub.page.findChild(GazeCompassWidget)
    pet = app.primary_instance
    render = pet._nearest_rendered_look_frame
    entry = MusicPackEntry("test", "曲库", "1.0.0", "", 1, "test.zip",
                           "https://example.invalid/test.zip", "a" * 64, 1000)

    def finish_catalog_during_render(angle):
        app.music_packs._on_catalog_finished(True, (entry,), "", False)
        return render(angle)

    monkeypatch.setattr(pet, "_nearest_rendered_look_frame", finish_catalog_during_render)
    point = QPoint(dial.width() - 8, dial.rect().center().y())
    qtbot.mousePress(dial, Qt.MouseButton.LeftButton, pos=point)
    assert hub.page.findChild(GazeCompassWidget) is dial and pet._fixed_look_degrees == 90
    assert button(hub.page, "actionsMusicPackDownload_test").isEnabled()
    qtbot.mouseRelease(dial, Qt.MouseButton.LeftButton, pos=point)
    qtbot.keyClick(dial, Qt.Key.Key_Right)
    assert pet._fixed_look_degrees == 112.5


def test_form_completion_changes_controls_without_a_ui_timer(make_app, qtbot, qapp):
    c = make_app("songyu", auto_form_switch_enabled=False)
    p = quick(c)
    click(p, "transformation_enterGuzheng", qtbot)
    command = c.multiform.action_finished(c._now_ms())
    c._execute_runtime_command(command)
    qtbot.waitUntil(lambda: c.ui.state.form == "guzheng" and p.theme.raw_accent == "#DFB072")
    assert button(p.scroll.widget(), "restore").isEnabled()
    assert button(p.scroll.widget(), "act_guzhengPlay").isVisible()
    assert any("此形态暂停" in line.text() for line in p.scroll.widget().findChildren(QLabel))
    click(p, "restore", qtbot)
    c._execute_runtime_command(c.multiform.action_finished(c._now_ms()))
    qtbot.waitUntil(lambda: p.theme.raw_accent == "#4FD1C5")


def test_focus_bypasses_hook_on_its_thread_and_restores_session_preferences(make_app, qapp, qtbot, monkeypatch):
    c = make_app()
    # Isolate keyboard ownership from the independent pixel/position hit test.
    monkeypatch.setattr(type(c.hover_snapshot), "hit_test", lambda self: True)
    assert c._hook_hit_test()
    p = quick(c)
    qtbot.waitUntil(lambda: c.ui.focus_blocks_digits)
    assert not c._hook_hit_test() and c.hook.enabled
    p.close()
    qtbot.waitUntil(lambda: not c.ui.focus_blocks_digits)
    assert c._hook_hit_test()
    hub = c.ui.open_hub("behavior")
    qtbot.waitUntil(lambda: c.ui.focus_blocks_digits)
    click(hub.page, "hover_digits_enabled", qtbot)
    assert not c.hook.enabled
    hub.close()
    qtbot.waitUntil(lambda: not c.ui.focus_blocks_digits)
    assert not c.hook.enabled and not c.settings.hover_digits_enabled


def test_tray_shortcuts_and_live_checked_state(make_app, qtbot):
    c = make_app()
    menu = SlimTrayMenu(c.ui, c.window)
    assert menu.center.text() == "回到屏幕中央"
    assert not menu.switches["sound_enabled"].isVisible()
    assert len([a for a in menu.actions() if a.isEnabled() and a.isVisible() and not a.isSeparator()]) == 6
    assert len(menu.pet_menu.actions()) == 4
    assert all(not a.icon().isNull() for a in menu.pet_menu.actions())
    menu.open_hub.trigger()
    assert c.ui.hub.isVisible()
    menu.switches["wander_enabled"].trigger()
    assert c.settings.wander_enabled
    next(a for a in menu.pet_menu.actions() if a.text() == "宋玉").trigger()
    menu.aboutToShow.emit()
    assert menu.switches["sound_enabled"].isVisible() and "宋玉" in menu.header.text()
    assert len([a for a in menu.actions() if a.isEnabled() and a.isVisible() and not a.isSeparator()]) == 9


def test_behavior_preferences_keep_child_values_and_report_failed_hook(make_app, qtbot):
    c = make_app(wander_enabled=True, wander_intensity="active", gaze_mode="always")
    hub = c.ui.open_hub("behavior")
    assert any("始终注视时暂停" in line.text() for line in hub.page.findChildren(QLabel))
    assert not button(hub.page, "wander_intensity_active").isEnabled()
    click(hub.page, "gaze_enabled", qtbot)
    assert not button(hub.page, "gaze_mode_always").isEnabled()
    assert button(hub.page, "wander_intensity_active").isEnabled()
    assert c.settings.gaze_mode == "always" and c.settings.wander_intensity == "active"
    assert all(hub.page.findChild(QWidget, f"keycap{n}") is not None for n in range(10))
    c._hook_failed("test")
    assert "不可用" in hub.page.hook_status.text()


def test_display_about_system_switch_and_real_pixel_sizes(make_app, qtbot, monkeypatch):
    from PySide6.QtWidgets import QSlider, QSpinBox
    c = make_app("songyu")
    c.dispatch_menu(MenuCommand("about"))
    h = c.ui.hub
    assert h.page_key == "updates_feedback" and h.page.findChild(QWidget, "aboutCard") is not None
    h.show_page("display")
    assert "444×573" in button(h.page, "scale_150").toolTip()
    assert "888×1146" in button(h.page, "scale_300").toolTip()
    slider = h.page.findChild(QSlider, "scaleSlider")
    spin = h.page.findChild(QSpinBox, "scaleSpinBox")
    assert slider is not None and (slider.minimum(), slider.maximum()) == (50, 300)
    assert spin is not None and (spin.minimum(), spin.maximum()) == (50, 300)
    spin.setValue(240)
    assert c.settings.scale_percent == 240
    assert h.page.findChild(QLabel, "scalePixelLabel").text() == "710×917 px"
    click(h.page, "scale_300", qtbot)
    assert c.settings.scale_percent == 300
    assert c.window.scale_percent == 300
    click(h.page, "ui_theme_light", qtbot)
    assert not h.theme.dark and c.settings_store.saved[-1].ui_theme == "light"
    click(h.page, "ui_theme_dark", qtbot)
    assert h.theme.dark and c.settings_store.saved[-1].ui_theme == "dark"
    monkeypatch.setattr("shiyi_desktop_pet.ui.theme.system_is_dark", lambda: False)
    click(h.page, "ui_theme_system", qtbot)
    assert not h.theme.dark
    monkeypatch.setattr("shiyi_desktop_pet.ui.theme.system_is_dark", lambda: True)
    platform_hints().colorSchemeChanged.emit(Qt.ColorScheme.Dark)
    assert h.theme.dark
    c.dispatch_menu(MenuCommand("pet", "shiyi"))
    assert "288×312" in button(h.page, "scale_150").toolTip()
    assert "576×624" in button(h.page, "scale_300").toolTip()
    assert h.page.findChild(SpiritPillButton, "effects_quality_full") is None


def test_controls_fit_minimum_window_without_horizontal_clipping(make_app, qapp):
    hub = make_app("songyu").ui.open_hub()
    hub.resize(hub.minimumSize())
    for page in ("display", "behavior", "actions", "gallery"):
        hub.show_page(page)
        qapp.processEvents()
        assert hub.scroll.horizontalScrollBar().maximum() == 0, page
        assert hub.page.width() <= hub.scroll.viewport().width()


@pytest.mark.parametrize(("command", "field", "original"), [
    (MenuCommand("ui_theme", "dark"), "ui_theme", "system"),
    (MenuCommand("toggle", True, "menu_details_enabled"), "menu_details_enabled", False),
])
def test_failed_ui_settings_write_keeps_effective_preference(make_app, monkeypatch, command, field, original):
    c = make_app()
    hub = c.ui.open_hub("display")
    def fail(settings):
        raise OSError("只读设置")
    monkeypatch.setattr(c.settings_store, "save", fail)
    c.ui.run(command)
    assert getattr(c.settings, field) == original
    assert "只读设置" in hub.status.text()


def test_quick_center_and_scale_update_placement_while_actions_keep_it_stable(make_app, qtbot):
    from shiyi_desktop_pet.ui.widgets import ScaleControl

    c = make_app()
    c.window.move(8, 12)
    p = quick(c)
    original = p.geometry()
    click(p, "act_jumping", qtbot)
    assert p.geometry() == original
    click(p.scroll.widget(), "center", qtbot)
    assert p._body == c.window.body_global_rect().toAlignedRect()
    p.findChild(ScaleControl).spinbox.setValue(150)
    assert p._body == c.window.body_global_rect().toAlignedRect()
    assert p.isVisible()


def test_nested_presentation_tick_preserves_pending_geometry(make_app):
    window = make_app().window
    original = window.geometry()
    first = window.pet_position() + QPointF(20, 10)
    second = first + QPointF(40, 30)
    with window.presentation_tick():
        window.move_pet(first)
        with window.presentation_tick():
            assert window.pet_position() == first
            window.move_pet(second)
        assert window.pet_position() == second
        assert window.geometry() == original
    assert window.geometry() == original.translated(60, 40)


def test_resident_drag_cancellation_refreshes_open_hub_and_restores_gaze(make_app, qtbot):
    c = make_app("nangongwan", gaze_mode="always", form_switch_mode="transition")
    hub = c.ui.open_hub("actions")
    assert hub.page.compass is not None
    click(hub.page, "transformation_moonlitRooftop", qtbot)
    c._execute_runtime_command(c.multiform.action_finished(c._now_ms(), lambda _: 100))
    qtbot.waitUntil(lambda: hub.page.compass is None)
    assert c.ui.state.form == "moonlitRooftop" and c.ui.state.any_gaze
    c.window.drag_started.emit()
    qtbot.waitUntil(lambda: hub.page.compass is not None)
    assert c.ui.state.form == "default"


def test_public_action_outside_all_form_pools_can_be_played(make_app, qtbot, monkeypatch):
    c = make_app()
    original_forms = c.catalog.forms
    # Model a valid third-party manifest that exposes a manual-only action.
    form = replace(original_forms[0], interaction_actions=tuple(a for a in original_forms[0].interaction_actions
                                                                if a != "waving"))
    monkeypatch.setattr(c.catalog, "forms", (form,))
    monkeypatch.setitem(c.catalog._form_map, form.key, form)
    hub = c.ui.open_hub("actions")
    click(hub.page, "category_other", qtbot)
    assert hub.page.action_list.currentItem().text() == "抬爪招呼"
    click(hub.page, "playAction", qtbot)
    assert c.current_action == "waving"
    click(hub.page, "actionDetails", qtbot)
    assert c.settings.menu_details_enabled and "每帧" in hub.page.detail.text()


def test_form_switch_and_pin_keep_active_popup_and_keyboard_focus(make_app, qapp, qtbot):
    c = make_app("songyu", auto_form_switch_enabled=False, form_switch_mode="instant")
    c.start()
    p = quick(c)
    click(p.scroll.widget(), "pin", qtbot)
    qapp.processEvents()
    assert p.isVisible() and not c.settings.always_on_top
    qtbot.waitUntil(lambda: c.ui.focus_blocks_digits)
    click(p.scroll.widget(), "transformation_enterGuzheng", qtbot)
    assert c.multiform.current_form == "guzheng" and p.isVisible()
    assert button(p.scroll.widget(), "restore").isVisible()


def test_optional_effects_and_packaged_notices_are_reachable(make_app, qtbot, monkeypatch, tmp_path):
    from shiyi_desktop_pet.ui import coordinator
    c = make_app()
    monkeypatch.setattr(AnimationCatalog, "has_optional_effects", property(lambda self: True))
    hub = c.ui.open_hub("display")
    click(hub.page, "effects_quality_simplified", qtbot)
    assert c.settings.effects_quality == "simplified"
    notice = tmp_path / "THIRD_PARTY_NOTICES.md"
    notice.write_text("License notices", encoding="utf-8")
    opened = []
    monkeypatch.setattr(coordinator.sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(coordinator.QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    hub.show_page("updates_feedback")
    click(hub.page, "notices", qtbot)
    assert Path(opened[0].toLocalFile()) == notice


def test_wallpaper_download_throttles_intermediate_progress(tmp_path, monkeypatch):
    from hashlib import sha256
    from io import BytesIO

    from shiyi_desktop_pet import _pack_archive_io, wallpaper_service

    chunk = 64 * 1024
    payload = b"x" * (8 * chunk)
    asset = replace(wallpaper_service.PET_WALLPAPERS["songyu"], size_bytes=len(payload),
                    sha256=sha256(payload).hexdigest())
    timestamps = iter((0, 0.02, 0.04, 0.11, 0.12, 0.15, 0.22, 0.23, 0.24))
    monkeypatch.setattr(_pack_archive_io, "monotonic", lambda: next(timestamps))
    progress = []
    saved = wallpaper_service.download_wallpaper(
        asset, tmp_path / "4k.png", opener=lambda *args, **kwargs: BytesIO(payload),
        on_progress=lambda done, total: progress.append((done, total)),
    )

    assert saved.read_bytes() == payload
    assert progress == [(n * chunk, len(payload)) for n in (0, 3, 6, 8)]


@pytest.mark.parametrize("page_key", ["gallery", "actions"])
def test_wallpaper_progress_updates_existing_button_and_rebuilds_only_on_transitions(
    make_app, qtbot, monkeypatch, tmp_path, page_key,
):
    from shiyi_desktop_pet import wallpaper_service

    app = make_app("songyu")
    # Keep independent online catalog refreshes out of this wallpaper progress test.
    app._auto_check_updates = False
    hub = app.ui.open_hub(page_key)
    rebuilds = []
    finish = Event()
    completed = []
    show_page = hub.show_page

    def track_rebuild(key, **kwargs):
        rebuilds.append(key)
        return show_page(key, **kwargs)

    def download(asset, destination, *, on_progress, **kwargs):
        on_progress(asset.size_bytes // 2 + 1, asset.size_bytes)
        if finish.wait(5):
            on_progress(asset.size_bytes, asset.size_bytes)
        return destination

    monkeypatch.setattr(wallpaper_service, "download_wallpaper", download)
    monkeypatch.setattr(hub, "show_page", track_rebuild)
    app.wallpapers.completed.connect(lambda *args: completed.append(args))
    name = f"{page_key}Wallpaper_songyu"
    destination = tmp_path / "saved.png"
    try:
        assert app.wallpapers.start_download("songyu", destination)
        page = hub.page
        wallpaper_button = button(page, name)
        assert not wallpaper_button.isEnabled()
        qtbot.waitUntil(lambda: "50%" in wallpaper_button.text())
        assert hub.page is page and button(hub.page, name) is wallpaper_button
        assert rebuilds == [page_key]
    finally:
        finish.set()
    qtbot.waitUntil(lambda: bool(completed))
    assert rebuilds == [page_key, page_key]
    assert hub.page is not page and button(hub.page, name).isEnabled()
    assert app.wallpapers.progress_pet_id is None


def test_wallpaper_shutdown_cancels_joins_and_cleans_up_worker(tmp_path, qapp):
    from io import BytesIO

    from shiyi_desktop_pet.wallpaper_service import WallpaperDownloadController

    read_started = Event()

    class BlockingResponse(BytesIO):
        def read(self, size):
            cancel = controller._cancel_event
            read_started.set()
            assert cancel.wait(5)
            return super().read(size)

    controller = WallpaperDownloadController(opener=lambda *args, **kwargs: BlockingResponse(b"wallpaper"))
    notices = []
    controller.stateChanged.connect(lambda: notices.append(controller.progress_pet_id))
    controller.completed.connect(lambda *args: notices.append(args))
    controller.failed.connect(lambda *args: notices.append(args))
    destination = tmp_path / "wallpaper.png"

    assert controller.start_download("songyu", destination)
    worker = controller._worker
    try:
        assert read_started.wait(2)
        controller._doneRelay.emit("songyu", str(destination), "", False)
    finally:
        controller.shutdown()
    qapp.processEvents()

    assert worker is not None and not worker.is_alive()
    assert notices == [None]
    assert not controller.busy and not controller.start_download("songyu", destination)
    assert not destination.exists() and not list(tmp_path.glob(".wallpaper-*.tmp"))


@pytest.mark.parametrize("controller_name, key", [
    ("AddonPackController", "songyu/wide-spells"),
    ("MusicPackController", "soundtrack"),
])
def test_modular_shutdown_ignores_already_queued_worker_signals(qapp, controller_name, key):
    from shiyi_desktop_pet import modular_pack_service
    from shiyi_desktop_pet.hd_pack_service import HdPackTaskState

    controller = getattr(modular_pack_service, controller_name)()
    cancel = controller._cancels[key] = Event()
    controller._tasks[key] = HdPackTaskState(phase="downloading", bytes_total=10)
    notices = []
    controller.stateChanged.connect(lambda: notices.append("changed"))
    controller.packInstalled.connect(lambda *args: notices.append(args))
    controller._taskProgress.emit(key, 10, 10)
    controller._taskPhase.emit(key, "extracting")
    controller._taskFinished.emit(key, True, "", False)
    controller._catalogFinished.emit(True, (object(),), "", False)

    controller.shutdown()
    qapp.processEvents()

    assert cancel.is_set() and not controller.is_busy
    assert notices == [] and controller.catalog == ()
    assert controller.task_for_key(key).phase == "idle"
