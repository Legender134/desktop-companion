"""The tray keeps global recovery and session commands within one click."""

from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import QMenu

from ..menu_controller import MenuCommand
from .icons import icon
from .theme import stylesheet


class SlimTrayMenu(QMenu):
    def __init__(self, manager, parent=None):
        super().__init__(parent)
        self.manager = manager
        self._instance_id = None
        self._theme = None
        self._choices = ()
        self._portraits = {}
        self.pet_menu = QMenu("切换灵伴", self)
        self.header = self.addAction("")
        self.header.setEnabled(False)
        self.addSeparator()
        self.open_hub = self.addAction("打开灵伴主控台…", self._open_hub)
        self.desktop_menu = self.addMenu("桌面实例")
        self._desktop_signature = None
        self.center = self.addAction("回到屏幕中央", lambda: self._run(MenuCommand("center")))
        self.speak = self.addAction("说句话", lambda: self._run(MenuCommand("speak")))
        self.speak.setObjectName("speak")
        self.addSeparator()
        self.switches = {}
        for key, title in (("wander_enabled", "自动闲逛"), ("sound_enabled", "动作音效"),
                           ("voice_enabled", "角色语音"), ("always_on_top", "始终置顶")):
            action = self.addAction(title)
            action.setObjectName(key)
            action.setCheckable(True)
            action.triggered.connect(lambda checked, k=key: self._run(MenuCommand("toggle", checked, k)))
            self.switches[key] = action
        self.addSeparator()
        self.quit = self.addAction("退出桌面灵伴", lambda: manager.run(MenuCommand("quit")))
        self.aboutToShow.connect(self._opened)
        self.aboutToHide.connect(self._closed)
        self.refresh()

    def _opened(self):
        instance = self.manager.state.instance
        # Qt hides the menu before emitting the selected action's triggered signal.
        self._instance_id = instance.instance_id if instance is not None else None
        self.manager.tray_opened(self)
        self.refresh()

    def _closed(self):
        self.manager.tray_closed(self)

    @property
    def state(self):
        return self.manager.state_for(self._instance_id)

    def _run(self, command):
        self.manager.run(command, instance_id=self._instance_id)

    def _open_hub(self):
        live = self.manager.app.instance_router.resolve_target(self._instance_id)
        self.manager.open_hub(instance_id=live.instance_id if live else None)

    def _sync_desktop(self):
        app = self.manager.app
        signature = tuple((pet.instance_id, pet.catalog.display_name, pet.window.isVisible())
                          for pet in app.instances.values())
        if signature == self._desktop_signature:
            return
        self._desktop_signature = signature
        menu = self.desktop_menu
        for action in menu.actions():
            submenu = action.menu()
            if submenu is not None and submenu is not self.pet_menu:
                submenu.deleteLater()
        menu.clear()
        for n, (instance_id, name, visible) in enumerate(signature, 1):
            entry = menu.addMenu(f"{n} · {name}")
            entry.setObjectName(instance_id)
            for title, command in (
                ("召唤到前台", MenuCommand("focus_instance", instance_id=instance_id)),
                ("隐藏" if visible else "显示", MenuCommand("instance_visible", not visible, instance_id=instance_id)),
                ("收回桌面", MenuCommand("close_instance", instance_id=instance_id)),
            ):
                entry.addAction(title, lambda checked=False, cmd=command: self.manager.run(cmd))
        if signature:
            menu.addSeparator()
            menu.addAction("全部显示", app.show_all_instances)
            menu.addAction("全部隐藏", app.hide_all_instances)
            menu.addMenu(self.pet_menu)
        else:
            menu.addAction("召唤到桌面", lambda: self.manager.open_hub("gallery"))

    def refresh(self):
        s = self.state
        theme = s.theme()
        if self._theme != theme:
            self._theme = theme
            self.setStyleSheet(stylesheet(theme))
            self.open_hub.setIcon(icon("hub", theme.accent))
            self.center.setIcon(icon("center", theme.accent))
            self.quit.setIcon(icon("exit", theme.muted))
        self._sync_desktop()
        available = s.instance is not None
        for action in (self.pet_menu.menuAction(), self.center, *self.switches.values()):
            action.setEnabled(available)
        if not available:
            self.header.setText("桌面灵伴")
            self.speak.setVisible(False)
            self.speak.setEnabled(False)
            for action in (*self.switches.values(), *self.pet_menu.actions()):
                action.setChecked(False)
            self.switches["sound_enabled"].setVisible(False)
            self.switches["voice_enabled"].setVisible(False)
            return
        self.header.setText(f"{s.catalog.display_name} · {s.form_label}")
        if self._choices != s.snapshot.choices:
            self._choices = s.snapshot.choices
            self.pet_menu.clear()
            self._portraits.clear()
            for key, title in self._choices:
                action = self.pet_menu.addAction(title)
                action.setData(key)
                action.setCheckable(True)
                action.triggered.connect(lambda _=False, k=key: self._run(MenuCommand("pet", k)))
        for action in self.pet_menu.actions():
            key = action.data()
            picture = s.preview(key)
            stamp = picture.avatar.cacheKey() if picture else 0
            if self._portraits.get(key) != stamp:
                self._portraits[key] = stamp
                action.setIcon(QIcon(QPixmap.fromImage(picture.avatar)) if picture else QIcon())
            action.setChecked(key == s.pet_id)
        for key, a in self.switches.items():
            a.setChecked(getattr(s.settings, key))
        self.switches["sound_enabled"].setVisible(s.catalog.has_audio)
        self.switches["voice_enabled"].setVisible(s.has_voice)
        self.speak.setVisible(s.has_voice)
        self.speak.setEnabled(s.settings.voice_enabled or s.settings.voice_subtitles_enabled)
