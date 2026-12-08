"""Own transient UI, with no polling timer and no atlas loader."""

from pathlib import Path
from dataclasses import replace
import sys

from PySide6.QtCore import QMetaObject, QObject, Qt, QUrl, Slot
from PySide6.QtGui import QDesktopServices

from .state import UIState
from .theme import platform_hints, prepare_surface_fonts


class CompanionUIManager(QObject):
    def __init__(self, app):
        super().__init__(app.window)
        self.app = app
        self.state = UIState(app)
        self.popover = None
        self.hub = None
        self.active_tray = None
        self._refocus_after_pin = None
        self.in_command = False
        self.focus_blocks_digits = False
        self._signature = None
        self._direction = None
        self._pending = False
        self._stopped = False
        hints = platform_hints()
        self._connections = [
            app.qapp.focusChanged.connect(self._focus_changed),
            app.qapp.focusWindowChanged.connect(self._window_focus),
            app.qapp.applicationStateChanged.connect(self._activation_changed),
            hints.colorSchemeChanged.connect(self._appearance_changed),
            hints.accessibility().contrastPreferenceChanged.connect(self._appearance_changed),
            app.qapp.paletteChanged.connect(self._appearance_changed),
            app.music.stateChanged.connect(self.runtime_changed),
        ]

    def open_popover(self, point):
        from .quick_popover import PetQuickPopover
        if self._stopped:
            return
        self.refresh()
        if self.popover is None:
            prepare_surface_fonts()
            self.popover = PetQuickPopover(self, tuning=self.app.tuning)
            self.popover.dismissed.connect(self._popover_closed)
        self.popover.open_at(self.app.window.body_global_rect().toAlignedRect(), point)
        self._remember()

    def open_hub(self, page=None):
        from .hub_window import CompanionHubWindow
        if self._stopped:
            return
        self.refresh()
        self.close_popover()
        if self.hub is None:
            prepare_surface_fonts()
            self.hub = CompanionHubWindow(self, tuning=self.app.tuning)
            self.hub.dismissed.connect(self._hub_closed)
        if isinstance(page, str):
            self.hub.show_page("display" if page == "about" else page)
        if self.hub.isMinimized():
            self.hub.showNormal()
        self.hub.show()
        self.hub.raise_()
        self.hub.activateWindow()
        if page == "about":
            self.hub.scroll.ensureWidgetVisible(self.hub.page.about_card)
        self._remember()
        return self.hub

    def _popover_closed(self):
        if self._refocus_after_pin is self.popover:
            self._refocus_after_pin = None
        self.popover = None
        self._window_focus(self.app.qapp.focusWindow())

    def _hub_closed(self):
        if self._refocus_after_pin is self.hub:
            self._refocus_after_pin = None
        self.hub = None
        self._window_focus(self.app.qapp.focusWindow())

    def close_popover(self, *_):
        if self.popover is not None:
            self.popover.close()

    def _focus_changed(self, old, new):
        if new is not None:
            self._set_focus(any(new.window() is w for w in (self.hub, self.popover)))
        else:
            self._window_focus(self.app.qapp.focusWindow())

    def _window_focus(self, handle):
        owner = self._refocus_after_pin
        if owner is not None and handle is not None:
            if handle is self.app.window.windowHandle():
                owner.activateWindow()
                self._set_focus(True)
                return
            if handle is owner.windowHandle():
                QMetaObject.invokeMethod(self, "_finish_pin_focus", Qt.ConnectionType.QueuedConnection)
            else:
                self._refocus_after_pin = None
        self._set_focus(handle is not None and any(
            w is not None and w.windowHandle() is handle for w in (self.hub, self.popover)
        ))

    def pet_flags_changed(self):
        # Re-showing a reflagged pet can enqueue a native activation even with
        # WA_ShowWithoutActivating. Return that one focus transfer to its owner.
        owner = self.popover or self.hub
        if owner and (owner is self.popover or owner.isActiveWindow()):
            self._refocus_after_pin = owner
            owner.activateWindow()

    def is_pin_focus_transfer(self, panel):
        return self._refocus_after_pin is panel and self.app.qapp.activeWindow() is self.app.window

    @Slot()
    def _finish_pin_focus(self):
        if self.app.qapp.activeWindow() is self._refocus_after_pin:
            self._refocus_after_pin = None

    def _activation_changed(self, state):
        if state != Qt.ApplicationState.ApplicationActive:
            self._set_focus(False)
            if not self.in_command:
                self._refocus_after_pin = None
                self.close_popover()
        else:
            self._window_focus(self.app.qapp.focusWindow())

    def _set_focus(self, owned):
        if self.focus_blocks_digits != owned:
            self.focus_blocks_digits = owned
            if self.hub:
                self.hub.sync_hook()

    def hook_status(self):
        if not self.app._hook_available:
            return "监听不可用 · 本次会话已停用"
        if not self.app.settings.hover_digits_enabled:
            return "监听已关闭"
        if not self.app._started:
            return "等待启动监听"
        return "面板输入中 · 数字键放行" if self.focus_blocks_digits else "监听中 · 悬停时响应"

    def startup_enabled(self):
        try:
            return self.app.startup_manager.is_enabled()
        except OSError as error:
            self.app.logger.warning("Cannot read startup preference: %s", error)
            return False

    def _revision(self):
        s = self.state
        # Fine-grained override signals preserve editors, focus and scroll during a drag.
        settings = s.settings
        globals_only = replace(settings, pet_overrides={}) if settings.pet_overrides else settings
        music = s.app.music
        music_sig = (
            music.has_music,
            music.has_form_music,
            music.current_track.id if music.current_track else None,
            music.paused,
            music.playing,
            len(music.tracks),
        )
        return (id(s.catalog), id(s.snapshot), globals_only, s.form, s.app.multiform.engaged,
                s.app.multiform.exit_requested, self.app._hook_available, self.app._started, music_sig)

    def _remember(self):
        self._signature = self._revision()
        self._direction = self.app._fixed_look_degrees

    def runtime_changed(self):
        # Timeline notifications can occur halfway through a switch or form transition.
        if ((self.hub or self.popover or self.active_tray) and not self._pending
                and (self._signature != self._revision() or self._direction != self.app._fixed_look_degrees)):
            self._pending = True
            QMetaObject.invokeMethod(self, "_drain", Qt.ConnectionType.QueuedConnection)

    @Slot()
    def _drain(self):
        self._pending = False
        self.refresh()

    def _appearance_changed(self, *_):
        self.refresh(force=True)

    def reanchor_popover(self):
        if self.popover:
            self.popover.reanchor(self.app.window.body_global_rect().toAlignedRect())

    def refresh(self, *, force=False):
        if self._stopped or not (self.hub or self.popover or self.active_tray):
            return
        changed = force or self._signature != self._revision()
        direction_changed = self._direction != self.app._fixed_look_degrees
        self._remember()
        if changed and self.active_tray:
            self.active_tray.refresh()
        if self.popover and (changed or direction_changed):
            self.popover.refresh()
        if self.hub:
            if changed or (direction_changed and self.hub.page_key == "behavior"):
                self.hub.refresh()
            elif direction_changed:
                self.hub.sync_direction()

    def _status(self, message):
        if self.hub:
            self.hub.set_status(message)
        if self.popover:
            self.popover.set_status(message)

    def run(self, command):
        if self.in_command:
            return
        self._refocus_after_pin = None
        self.in_command = True
        try:
            self._status("")
            if command.kind in {"pet", "pack_tier_mode", "hd_pack_mode"}:
                if command.kind == "pet" and command.value == self.state.pet_id:
                    return
                self._status("正在切换灵伴…" if command.kind == "pet" else "正在切换资源画质…")
                if self.popover:
                    self.popover.repaint()
                if self.hub:
                    self.hub.repaint()
            self.app.dispatch_menu(command)
            self._status("")
        except Exception as error:
            self.app.logger.exception("Companion UI command failed: %s", command.kind)
            self.refresh(force=True)
            self._status(f"操作未完成 · {error}")
        finally:
            self.in_command = False

    def open_notices(self):
        root = Path(sys._MEIPASS) if hasattr(sys, "_MEIPASS") else Path(__file__).resolve().parents[3]
        path = root / "THIRD_PARTY_NOTICES.md"
        if not path.is_file() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self._status("未能打开第三方开源声明。")

    def shutdown(self):
        self._stopped = True
        self.active_tray = None
        self.close_popover()
        if self.hub:
            self.hub.close()
        self.app.tuning.flush()
        for connection in self._connections:
            QObject.disconnect(connection)
        self._connections.clear()
        self.focus_blocks_digits = False
