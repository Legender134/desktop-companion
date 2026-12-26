"""Own transient UI and sample telemetry only while monitoring surfaces are visible."""

from pathlib import Path
from dataclasses import replace
import sys
import threading
from time import monotonic

from PySide6.QtCore import QMetaObject, QObject, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices

from ..resource_monitor import ProcessResourceSampler
from .state import UIState
from .theme import platform_hints, prepare_surface_fonts


_SELECTION_COMMANDS = {"pet", "pack_tier_mode", "hd_pack_mode"}


class CompanionUIManager(QObject):
    _hardware_ready = Signal(str)

    def __init__(self, app):
        super().__init__(app._host_root)
        self.app = app
        self.state = UIState(app)
        self.popover = None
        self.hub = None
        self.chat_input = None
        self.resource_hud = None
        self.active_tray = None
        self._refocus_after_pin = None
        self.in_command = False
        self._switching = False
        self._pending_selection = None
        self.focus_blocks_digits = False
        self._revisions = {}
        self._saved_quick_drafts = {}
        self._shared_sampler = None
        self._hw_probe_started = False
        self._hw_summary = "正在检测硬件能力…"
        self._hardware_ready.connect(self._set_hardware_summary, Qt.ConnectionType.QueuedConnection)
        self._resource_listeners = set()
        self._resource_snapshot = None
        self._sampled_at = 0.0
        self._resource_timer = QTimer()
        self._resource_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._resource_timer.setInterval(1000)
        self._resource_timer.timeout.connect(self._publish_resources)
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
            app.ai_conversation.scopeChanged.connect(self._prune_saved_quick_drafts),
        ]

    def _prune_saved_quick_drafts(self):
        service = self.app.ai_conversation
        for scope in tuple(self._saved_quick_drafts):
            if scope[-1] != service.credential_generation(scope[1]):
                del self._saved_quick_drafts[scope]

    def save_quick_draft(self, scope, text):
        if scope is None:
            return
        service = self.app.ai_conversation
        if scope[-1] != service.credential_generation(scope[1]):
            self._saved_quick_drafts.pop(scope, None)
            return
        if text:
            self._saved_quick_drafts[scope] = text
        else:
            self._saved_quick_drafts.pop(scope, None)

    def pop_saved_quick_draft(self, scope):
        self._prune_saved_quick_drafts()
        return self._saved_quick_drafts.pop(scope, "")

    def redact_saved_quick_drafts(self, *secrets):
        from ..diagnostic_redaction import redact_draft_credentials
        if not any(secrets):
            return
        for scope, text in tuple(self._saved_quick_drafts.items()):
            cleaned = redact_draft_credentials(text, extra_secrets=secrets)
            if cleaned:
                self._saved_quick_drafts[scope] = cleaned
            else:
                self._saved_quick_drafts.pop(scope, None)

    def shared_resource_sampler(self) -> ProcessResourceSampler:
        if self._shared_sampler is None:
            self._shared_sampler = ProcessResourceSampler()
            self._prewarm_hardware_probe()
        return self._shared_sampler

    def _prewarm_hardware_probe(self) -> None:
        if self._hw_probe_started or self._stopped:
            return
        self._hw_probe_started = True
        from ..hardware_capabilities import cached_hardware_capabilities, probe_hardware_capabilities

        self._hw_summary = cached_hardware_capabilities().summary_label

        def _worker():
            try:
                summary = probe_hardware_capabilities().summary_label
            except Exception:
                summary = "硬件能力未知"
            if not self._stopped:
                try:
                    self._hardware_ready.emit(summary)
                except RuntimeError:
                    pass  # The Qt host was destroyed during the probe.

        threading.Thread(target=_worker, name="hw-cap-probe", daemon=True).start()

    @Slot(str)
    def _set_hardware_summary(self, summary):
        if self._stopped:
            return
        self._hw_summary = summary
        if self._resource_snapshot is not None:
            self._resource_snapshot = replace(self._resource_snapshot, hw_summary=summary)
            self._distribute_resources()

    def _sample_resources(self):
        snap = self.shared_resource_sampler().sample(self.app, include_capabilities=False)
        self._resource_snapshot = replace(snap, hw_summary=self._hw_summary)
        self._sampled_at = monotonic()

    def resource_snapshot(self):
        # The timer owns sampling while active. Joining surfaces and theme
        # refreshes reuse its current sample even if a tick is due.
        if self._resource_snapshot is None or (
            not self._resource_timer.isActive() and monotonic() - self._sampled_at >= 1
        ):
            self._sample_resources()
        return self._resource_snapshot

    def watch_resources(self, listener):
        if self._stopped:
            return
        snapshot = self.resource_snapshot()
        self._resource_listeners.add(listener)
        if not self._resource_timer.isActive():
            self._resource_timer.start()
        listener(snapshot)

    def unwatch_resources(self, listener):
        self._resource_listeners.discard(listener)
        if not self._resource_listeners:
            self._resource_timer.stop()

    def _publish_resources(self):
        if self._resource_listeners:
            self._sample_resources()
            self._distribute_resources()

    def _distribute_resources(self):
        for listener in tuple(self._resource_listeners):
            if listener in self._resource_listeners:
                listener(self._resource_snapshot)

    def state_for(self, instance_id):
        return UIState(self.app, instance_id)

    def open_popover(self, instance_id=None, point=None):
        from .quick_popover import PetQuickPopover
        if self._stopped:
            return
        if point is None:
            point, instance_id = instance_id, None
        instance = self.app.instance_router.resolve_target(instance_id)
        if instance is None:
            return
        instance_id = instance.instance_id
        if self.popover is not None and self.popover.state.instance_id != instance_id:
            previous = self.popover.state.instance
            if previous is not None:
                previous.clear_scale_preview()
            self.close_popover()
        if self.popover is None:
            prepare_surface_fonts()
            self.popover = PetQuickPopover(self, self.state_for(instance_id), tuning=self.app.tuning)
            self.popover.dismissed.connect(self._popover_closed)
        self._remember(self.popover)
        self.popover.open_at(instance.window.body_global_rect().toAlignedRect(), point)

    def open_hub(self, page=None, *, instance_id=None):
        from .hub_window import CompanionHubWindow
        if self._stopped:
            return
        instance = self.app.instance_router.resolve_target(instance_id)
        if instance is None and instance_id is not None:
            return
        instance_id = instance.instance_id if instance is not None else None
        if instance is None and page not in {"chat", "full_settings", "actions", "updates_feedback", "display", "about"}:
            page = "gallery"
        self.refresh()
        self.close_popover()
        composer = self.chat_input
        drafts = composer.drafts_for_hub() if composer is not None and page == "chat" else ()
        if composer is not None and page == "chat":
            composer._handed_off_to_hub = True
            for scope, _ in drafts:
                self._saved_quick_drafts.pop(scope, None)
        if self.hub is not None and self.hub.state.instance_id != instance_id:
            self.hub.select_instance(instance_id)
        key = "updates_feedback" if page == "about" else page
        if self.hub is None:
            prepare_surface_fonts()
            self.hub = CompanionHubWindow(self, self.state_for(instance_id), tuning=self.app.tuning,
                                          initial_page=key if isinstance(key, str) else "gallery")
            self.hub.dismissed.connect(self._hub_closed)
        elif isinstance(key, str):
            self.hub.show_page(key)
        if isinstance(page, str):
            if page == "chat" and instance is not None:
                self.hub.page.select_pet(instance.pet_id)
            for draft in drafts:
                self.hub.page.accept_quick_draft(*draft)
        if self.chat_input is composer:
            self.close_chat_input()
        if self.hub.isMinimized():
            self.hub.showNormal()
        self.hub.show()
        self.hub.raise_()
        self.hub.activateWindow()
        if page == "about" and getattr(self.hub.page, "about_card", None) is not None:
            self.hub.scroll.ensureWidgetVisible(self.hub.page.about_card)
        self._remember(self.hub)
        return self.hub

    def open_chat_input(self, instance_id):
        from .chat_input import PetChatInput
        if self._stopped:
            return None
        instance = self.app.instance_router.get(instance_id)
        if instance is None or not instance.window.isVisible() or instance.window.isMinimized():
            return None
        if not self.app.settings.ai_enabled:
            self.open_hub("chat", instance_id=instance_id)
            return None
        self.close_popover()
        if self.chat_input is not None and self.chat_input.state.instance_id != instance_id:
            self.close_chat_input()
        if self.chat_input is None:
            prepare_surface_fonts()
            self.chat_input = PetChatInput(self, self.state_for(instance_id))
            self.chat_input.dismissed.connect(self._chat_input_closed)
        self._remember(self.chat_input)
        self.chat_input.open()
        return self.chat_input

    def _chat_input_closed(self):
        self._revisions.pop(self.chat_input, None)
        if self._refocus_after_pin is self.chat_input:
            self._refocus_after_pin = None
        self.chat_input = None
        self._window_focus(self.app.qapp.focusWindow())

    def close_chat_input(self, *, instance_id=None):
        if self.chat_input is not None and (
            instance_id is None or self.chat_input.state.instance_id == instance_id
        ):
            self.chat_input.close()

    @property
    def resource_hud_visible(self) -> bool:
        return self.resource_hud is not None and self.resource_hud.isVisible()

    def open_resource_hud(self):
        from .resource_hud import ResourceHudWindow
        if self._stopped:
            return None
        if self.resource_hud is None:
            prepare_surface_fonts()
            self.resource_hud = ResourceHudWindow(self, self.state)
            self.resource_hud.dismissed.connect(self._resource_hud_closed)
        self.resource_hud.apply_theme()
        self.resource_hud.show()
        self.resource_hud.raise_()
        self._sync_resource_hud_toggles()
        return self.resource_hud

    def close_resource_hud(self):
        if self.resource_hud is not None:
            self.resource_hud.close()

    def toggle_resource_hud(self):
        if self.resource_hud_visible:
            self.close_resource_hud()
        else:
            self.open_resource_hud()

    def _resource_hud_closed(self):
        self.resource_hud = None
        self._sync_resource_hud_toggles()
        self._window_focus(self.app.qapp.focusWindow())

    def _sync_resource_hud_toggles(self):
        if self.popover is not None and hasattr(self.popover, "_sync_resource_hud_state"):
            self.popover._sync_resource_hud_state()
        if self.hub is not None and self.hub.page is not None and hasattr(self.hub.page, "_sync_resource_hud_toggle"):
            self.hub.page._sync_resource_hud_toggle()

    def _popover_closed(self):
        self._revisions.pop(self.popover, None)
        if self._refocus_after_pin is self.popover:
            self._refocus_after_pin = None
        self.popover = None
        self._window_focus(self.app.qapp.focusWindow())

    def _hub_closed(self):
        self._revisions.pop(self.hub, None)
        if self._refocus_after_pin is self.hub:
            self._refocus_after_pin = None
        self.hub = None
        self._window_focus(self.app.qapp.focusWindow())

    def close_popover(self, *_, instance_id=None):
        if self.popover is not None and (
            instance_id is None or self.popover.state.instance_id == instance_id
        ):
            self.popover.close()

    def instance_removed(self, instance_id):
        self.close_popover(instance_id=instance_id)
        self.close_chat_input(instance_id=instance_id)
        if self.hub is not None and self.hub.state.instance_id == instance_id:
            if self.hub.page_key == "chat" or self.in_command:
                self.hub.state = self.hub.page.state = self.state_for(None)
                self._queue_refresh()
            else:
                self.hub.close()
        if self.active_tray is not None:
            # The host unregisters the instance after dismissing its surfaces.
            self._queue_refresh()

    def _focus_changed(self, old, new):
        if new is not None:
            self._set_focus(any(new.window() is w for w in (self.hub, self.popover, self.chat_input, self.resource_hud)))
        else:
            self._window_focus(self.app.qapp.focusWindow())

    def _window_focus(self, handle):
        owner = self._refocus_after_pin
        if owner is not None and handle is not None:
            instance = owner.state.instance
            if instance is not None and handle is instance.window.windowHandle():
                owner.activateWindow()
                self._set_focus(True)
                return
            if handle is owner.windowHandle():
                QMetaObject.invokeMethod(self, "_finish_pin_focus", Qt.ConnectionType.QueuedConnection)
            else:
                self._refocus_after_pin = None
        self._set_focus(handle is not None and any(
            w is not None and w.windowHandle() is handle for w in (self.hub, self.popover, self.chat_input, self.resource_hud)
        ))

    def pet_flags_changed(self, instance_id=None):
        # Re-showing a reflagged pet can enqueue a native activation even with
        # WA_ShowWithoutActivating. Return that one focus transfer to its owner.
        for owner in (self.popover, self.hub, self.chat_input):
            if owner is None or (instance_id is not None and owner.state.instance_id != instance_id):
                continue
            if owner is self.popover or owner.isActiveWindow():
                self._refocus_after_pin = owner
                owner.activateWindow()
                break

    def pet_visibility_changed(self, instance_id):
        if self._stopped:
            return
        if self.hub is not None and self.hub.page_key == "chat":
            self.hub.page._sync_conversation()
        if self.chat_input is not None and self.chat_input.state.instance_id == instance_id:
            self.chat_input._update_controls()

    def is_pin_focus_transfer(self, panel):
        instance = panel.state.instance
        return (self._refocus_after_pin is panel and instance is not None
                and self.app.qapp.activeWindow() is instance.window)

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
            self.app._publish_input_snapshot()
            if self.hub:
                self.hub.sync_hook()

    def hook_status(self):
        if not self.app._hook_available:
            return "监听不可用 · 本次会话已停用"
        if not self.app.settings.hover_digits_enabled:
            return "监听已关闭"
        if not self.app._host_started:
            return "等待启动监听"
        return "面板输入中 · 数字键放行" if self.focus_blocks_digits else "监听中 · 悬停时响应"

    def startup_enabled(self):
        try:
            return self.app.startup_manager.is_enabled()
        except OSError as error:
            self.app.logger.warning("Cannot read startup preference: %s", error)
            return False

    def _revision(self, state):
        instance = state.instance
        if instance is None:
            if state.instance_id is not None:
                return None, None
            return (id(state.snapshot), self.app.settings.ui_theme, self.app.settings.video_decode_mode), None
        # Fine-grained override signals preserve editors, focus and scroll during a drag.
        settings = state.settings
        globals_only = replace(settings, pet_overrides={}) if settings.pet_overrides else settings
        music = self.app.music
        music_sig = (
            state.has_music,
            state.music_config,
            state.can_import_music,
            music.current_track.id if music.current_track else None,
            music.paused,
            music.playing,
            len(state.form_music_tracks),
        )
        revision = (
            instance.instance_id, id(state.catalog), id(state.snapshot), globals_only, state.form,
            instance.multiform.engaged, instance.multiform.exit_requested,
            self.app._hook_available, self.app._started, music_sig,
            tuple((pet.instance_id, pet.pet_id) for pet in self.app.instances.values()),
        )
        return revision, instance._fixed_look_degrees

    def _remember(self, surface):
        self._revisions[surface] = self._revision(surface.state)

    def tray_opened(self, tray):
        self.active_tray = tray
        self._remember(tray)

    def tray_closed(self, tray):
        self.active_tray = None
        self._revisions.pop(tray, None)

    def _surfaces(self):
        return tuple(surface for surface in (self.active_tray, self.popover, self.hub, self.chat_input)
                     if surface is not None)

    def runtime_changed(self, _instance_id=None):
        # Timeline notifications can occur halfway through a switch or form transition.
        if not self._stopped and not self._pending and any(
            self._revisions.get(surface) != self._revision(surface.state) for surface in self._surfaces()
        ):
            self._queue_refresh()

    def _queue_refresh(self):
        if not self._pending:
            self._pending = True
            QMetaObject.invokeMethod(self, "_drain", Qt.ConnectionType.QueuedConnection)

    @Slot()
    def _drain(self):
        self._pending = False
        self.refresh()

    def _appearance_changed(self, *_):
        self.refresh(force=True)

    def notify_preview_ready(self, pet_id: str | None = None):
        """Publish a completed preview on the GUI thread without replacing editors."""
        self.refresh_previews(None if pet_id is None else (pet_id,))

    def refresh_previews(self, pet_ids=None):
        if self._stopped:
            return
        ids = None if pet_ids is None else frozenset(pet_ids)
        for surface in (self.hub, self.popover):
            if surface is not None:
                surface.refresh_previews(ids)
        if self.resource_hud_visible and (ids is None or self.state.pet_id in ids):
            self.resource_hud.apply_theme()

    def reanchor_popover(self, instance_id=None):
        if self.popover is not None and (instance_id is None or self.popover.state.instance_id == instance_id):
            instance = self.popover.state.instance
            if instance is not None:
                self.popover.reanchor(instance.window.body_global_rect().toAlignedRect())

    def refresh(self, *, force=False):
        if self._stopped:
            return
        if self.resource_hud_visible:
            self.resource_hud.apply_theme()
        for surface in self._surfaces():
            if surface not in self._surfaces():
                continue
            revision, direction = self._revision(surface.state)
            previous, previous_direction = self._revisions.get(surface, (None, None))
            self._revisions[surface] = revision, direction
            if revision is None and surface is not self.active_tray:
                surface.close()
                continue
            changed = force or revision != previous
            direction_changed = direction != previous_direction
            if changed or (direction_changed and (
                surface is self.popover or (surface is self.hub and surface.page_key == "behavior")
            )):
                if surface is self.popover:
                    surface.refresh(force=force)
                else:
                    surface.refresh()
            elif direction_changed and surface is self.hub:
                surface.sync_direction()

    def _status(self, message, *, tone="info"):
        if self.hub:
            self.hub.set_status(message, tone=tone)
        if self.popover:
            self.popover.set_status(message, tone=tone)

    def run(self, command, *, instance_id=None):
        if self._stopped:
            return
        if self.in_command:
            if self._switching and command.kind in _SELECTION_COMMANDS:
                self._pending_selection = (command, instance_id)
            return
        while not self._stopped:
            self._pending_selection = None
            self._run_one(command, instance_id)
            if self._pending_selection is None:
                break
            pending, target = self._pending_selection
            self._pending_selection = None
            # A failed loader can echo its own selection. Do not retry it forever.
            resolve = self.app.instance_router.resolve_target
            if ((pending.kind, pending.value, pending.target) == (command.kind, command.value, command.target)
                    and resolve(pending.instance_id or target) is resolve(command.instance_id or instance_id)):
                break
            command, instance_id = pending, target

    def _run_one(self, command, instance_id):
        router = self.app.instance_router
        target_id = command.instance_id if command.instance_id is not None else instance_id
        instance = router.resolve_target(target_id)
        if target_id is not None and instance is None and command.kind != "quit":
            return
        # Keep legacy command payloads for the original single-instance session.
        if (command.instance_id is None and target_id is not None and command.kind != "quit"
                and (target_id != "main" or len(router.instances) > 1)):
            command = replace(command, instance_id=target_id)
        # A theme change or quit may retire the page during dispatch, when
        # the reentrancy guard would reject its pending volume command.
        if command.kind != "voice_volume" and self.hub is not None and self.hub.page_key == "behavior":
            self.hub.flush_pending()
        self._refocus_after_pin = None
        self.in_command = True
        self._switching = command.kind in _SELECTION_COMMANDS
        try:
            self._status("")
            if self._switching:
                if command.kind == "pet" and instance is not None and command.value == instance.catalog.pet_id:
                    return
                self._status("正在切换灵伴…" if command.kind == "pet" else "正在切换资源画质…", tone="info")
                if self.popover:
                    self.popover.repaint()
                if self.hub:
                    self.hub.repaint()
            self.app.dispatch_menu(command)
            self._status("")
        except Exception as error:
            self.app.logger.exception("Companion UI command failed: %s", command.kind)
            self.refresh(force=True)
            self._status(f"操作未完成 · {error}", tone="error")
        finally:
            self._switching = False
            self.in_command = False

    def open_notices(self):
        root = Path(sys._MEIPASS) if hasattr(sys, "_MEIPASS") else Path(__file__).resolve().parents[3]
        path = root / "THIRD_PARTY_NOTICES.md"
        if not path.is_file() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self._status("未能打开第三方开源声明。", tone="error")

    def shutdown(self):
        if self.hub:
            self.hub.flush_pending()
        self._stopped = True
        self._resource_timer.stop()
        self._resource_listeners.clear()
        self.active_tray = None
        self.close_popover()
        self.close_chat_input()
        self.close_resource_hud()
        if self.hub:
            self.hub.close()
        self.app.tuning.flush()
        for connection in self._connections:
            QObject.disconnect(connection)
        self._connections.clear()
        if self._shared_sampler is not None:
            self._shared_sampler.close()
            self._shared_sampler = None
        self._revisions.clear()
        self._saved_quick_drafts.clear()
        self.focus_blocks_digits = False
