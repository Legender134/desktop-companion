"""Single non-modal, resizable companion control room."""

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QComboBox, QScrollArea, QWidget

from ..menu_controller import MenuCommand
from ..product import PRODUCT_NAME
from ..resource_locator import resource_path
from .chat_page import AIChatPage
from .full_settings_page import FullSettingsPage
from .hub_pages import ActionsPage, BehaviorPage, DisplayPage, GalleryPage
from .theme import apply_native_frame, stylesheet
from .updates_feedback_page import UpdatesFeedbackPage
from .widgets import ElidedLabel, Portrait, SpiritPillButton, column, label, row, rule


PAGES = (
    ("gallery", "灵伴馆", "gallery", GalleryPage),
    ("actions", "动作与罗盘", "compass", ActionsPage),
    ("behavior", "行为与声音", "behavior", BehaviorPage),
    ("chat", "AI 对话", "feedback", AIChatPage),
    ("display", "显示与系统", "display", DisplayPage),
    ("full_settings", "完全设置", "sliders", FullSettingsPage),
    ("updates_feedback", "更新与反馈", "update", UpdatesFeedbackPage),
)


class CompanionHubWindow(QWidget):
    dismissed = Signal()

    def __init__(self, manager, state, *, tuning=None):
        super().__init__(None, Qt.WindowType.Window)
        self.manager = manager
        self.state = state
        self.tuning = tuning
        self.updater = getattr(self.state.app, "updater", None)
        self.feedback_client = getattr(self.state.app, "feedback_client", None)
        self.hd_packs = getattr(self.state.app, "hd_packs", None)
        self.pet_store = getattr(self.state.app, "pet_store", None)
        self.addon_packs = getattr(self.state.app, "addon_packs", None)
        self.music_packs = getattr(self.state.app, "music_packs", None)
        self.wallpapers = getattr(self.state.app, "wallpapers", None)
        self.storage_migration = getattr(self.state.app, "storage_migration", None)
        self.tuning_target = self.state.pet_id
        self.theme = None
        self.setObjectName("hub")
        self.setWindowTitle("灵伴主控台")
        self.setWindowIcon(QIcon(str(resource_path("app.ico"))))
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setMinimumSize(700, 480)
        self.resize(860, 580)
        self.page_key = "gallery"
        self.browsing_pet_id = self.state.pet_id
        self._action_pet = self.state.pet_id
        self.all_forms = False
        self.category = "interact"
        self.music_category = "all"
        self.selected_action = None
        self.show_issues = False
        self.feedback_category = "bug"
        self.feedback_include_diagnostics = True
        self.feedback_content = ""
        self.feedback_contact = ""
        self.feedback_revision = 0
        self.feedback_pending = None
        self.chat_pet_id = self.state.pet_id
        self.chat_drafts = {}
        self.persona_drafts = {}
        self.quick_drafts = {}
        self._chat_scope_connection = self.state.app.ai_conversation.scopeChanged.connect(self._forget_old_accounts)
        self.rail = None
        self._rail_signature = None
        self.nav = {}
        self.page = None
        self.outer = row(self, 0)
        right = column(gap=0)
        self.outer.addLayout(right, 1)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setObjectName("pageViewport")
        right.addWidget(self.scroll)
        self.status = label("", "warning", wrap=True)
        self.status.setContentsMargins(18, 4, 18, 6)
        self.status.hide()
        right.addWidget(self.status)
        self.refresh()
        if self.tuning is not None:
            self.tuning.petOverridesChanged.connect(self._overrides_changed)
        if self.updater is not None:
            self.updater.stateChanged.connect(self._services_changed)
        if self.feedback_client is not None:
            self.feedback_client.stateChanged.connect(self._services_changed)
        if self.hd_packs is not None:
            self.hd_packs.stateChanged.connect(self._packs_changed)
            if (
                not self.hd_packs.catalog_loaded
                and not self.hd_packs.catalog_loading
                and getattr(self.state.app, "_auto_check_updates", False)
            ):
                self.hd_packs.refresh_catalog(silent=True)
        if self.pet_store is not None:
            self.pet_store.stateChanged.connect(self._packs_changed)
            if (
                not self.pet_store.catalog_loaded
                and not self.pet_store.catalog_loading
                and getattr(self.state.app, "_auto_check_updates", False)
            ):
                self.pet_store.refresh_catalog(silent=True)
        if self.addon_packs is not None:
            self.addon_packs.stateChanged.connect(self._packs_changed)
            if (
                not self.addon_packs.catalog_loaded
                and not self.addon_packs.catalog_loading
                and getattr(self.state.app, "_auto_check_updates", False)
            ):
                self.addon_packs.refresh_catalog(silent=True)
        if self.music_packs is not None:
            self.music_packs.stateChanged.connect(self._packs_changed)
            if (
                not self.music_packs.catalog_loaded
                and not self.music_packs.catalog_loading
                and getattr(self.state.app, "_auto_check_updates", False)
            ):
                self.music_packs.refresh_catalog(silent=True)
        if self.wallpapers is not None:
            self.wallpapers.stateChanged.connect(self._wallpapers_changed)
        if self.storage_migration is not None:
            self.storage_migration.stateChanged.connect(self._storage_changed)

    def refresh(self):
        if self.state.instance_id is None and self.state.instance is not None:
            self.state = self.manager.state_for(self.state.instance.instance_id)
        if self.page is not None:
            self.page.state = self.state
        if self._action_pet != self.state.pet_id:
            if self.tuning_target == self._action_pet:
                self.tuning_target = self.state.pet_id
            self._action_pet = self.state.pet_id
            self.all_forms = False
            self.category = "interact"
            self.selected_action = None
        if self.state.snapshot.by_id(self.tuning_target) is None:
            self.tuning_target = self.state.pet_id or next((p.pet_id for p in self.state.snapshot.pets), "")
        theme = self.state.theme()
        if theme != self.theme:
            self.theme = theme
            self.setStyleSheet(stylesheet(theme) + f"""
                QFrame[role="keycap"] {{ background: {theme.elevated}; border-radius: 5px;
                    border-bottom: 2px solid {theme.line}; }}
                QListWidget {{ background: {theme.canvas}; border: 1px solid {theme.line}; border-radius: 5px; }}
                QListWidget::item {{ padding-left: 7px; }}
                QListWidget::item:selected {{ background: {theme.tint}; color: {theme.accent}; }}
            """)
            apply_native_frame(self, theme)
        instance_choices = tuple((i.instance_id, i.catalog.display_name) for i in self.state.app.instances.values())
        signature = (self.theme, self.state.instance_id, self.state.pet_id, self.state.form_label,
                     id(self.state.snapshot), instance_choices)
        if signature != self._rail_signature:
            self._rail_signature = signature
            self._build_rail(instance_choices)
        else:
            self.update_tuning_badge()
            self.update_update_badge()
        self.show_page(self.page_key, keep_scroll=True)

    def _build_rail(self, instance_choices):
        if self.rail is not None:
            self.outer.removeWidget(self.rail)
            self.rail.hide()
            self.rail.deleteLater()
        self.rail = QWidget()
        self.rail.setObjectName("rail")
        self.rail.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.rail.setFixedWidth(160)
        rail = column(self.rail, 12, 6)
        brand = row(gap=7)
        mark = label("")
        mark.setPixmap(self.windowIcon().pixmap(QSize(30, 30), self.devicePixelRatioF()))
        brand.addWidget(mark)
        identity = column(gap=0)
        identity.addWidget(label(PRODUCT_NAME, "heading"))
        identity.addWidget(label("灵伴主控台", "caption"))
        brand.addLayout(identity, 1)
        rail.addLayout(brand)
        rail.addSpacing(8)
        self.nav.clear()
        for key, title, symbol, _ in PAGES:
            b = SpiritPillButton(title, lambda k=key: self.show_page(k), name=f"nav_{key}",
                                 symbol=symbol, theme=self.theme, checked=self.page_key == key, role="nav")
            b.setAccessibleName(title)
            b.setEnabled(self.state.instance is not None or key != "behavior")
            b.setIconSize(QSize(19, 19))
            self.nav[key] = b
            rail.addWidget(b)
            if key == "full_settings":
                badge_layout = row(b, 0)
                badge_layout.setContentsMargins(0, 0, 7, 0)
                badge_layout.addStretch()
                self.tuning_badge = label("", "tag")
                self.tuning_badge.setObjectName("tuningOverrideBadge")
                self.tuning_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                badge_layout.addWidget(self.tuning_badge, 0, Qt.AlignmentFlag.AlignVCenter)
            if key == "updates_feedback":
                badge_layout = row(b, 0)
                badge_layout.setContentsMargins(0, 0, 7, 0)
                badge_layout.addStretch()
                self.update_badge = label("", "tag")
                self.update_badge.setObjectName("updateAvailableBadge")
                self.update_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                badge_layout.addWidget(self.update_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        self.update_tuning_badge()
        self.update_update_badge()
        rail.addStretch()
        rail.addWidget(rule())
        if len(instance_choices) > 1:
            picker = QComboBox()
            picker.setObjectName("hubInstancePicker")
            picker.setAccessibleName("当前控制的桌面灵伴")
            picker.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            picker.setMinimumContentsLength(4)
            for n, (key, title) in enumerate(instance_choices, 1):
                picker.addItem(f"{n} · {title}", key)
            picker.setCurrentIndex(picker.findData(self.state.instance_id))
            picker.activated.connect(lambda index: self.select_instance(picker.itemData(index)))
            rail.addWidget(picker)
        if self.state.instance is not None:
            rail.addWidget(label("桌面使用中", "accent"))
            current = row(gap=6)
            current.addWidget(Portrait(self.state.preview(self.state.pet_id), self.state.catalog.display_name,
                                       self.theme, 34))
            identity = column(gap=1)
            identity.addWidget(ElidedLabel(self.state.catalog.display_name, "heading"))
            identity.addWidget(ElidedLabel(self.state.form_label, "caption"))
            current.addLayout(identity, 1)
            rail.addLayout(current)
        rail.addSpacing(5)
        quit_button = SpiritPillButton("退出桌面灵伴", lambda: self.run(MenuCommand("quit")),
                                      name="quit", role="quiet", symbol="exit", theme=self.theme)
        quit_button.setAccessibleName("退出桌面灵伴")
        rail.addWidget(quit_button)
        self.outer.insertWidget(0, self.rail)

    def run(self, command):
        self.manager.run(command, instance_id=self.state.instance_id)
        if command.kind == "focus_instance":
            self.select_instance(command.instance_id)

    def _forget_old_accounts(self):
        service = self.state.app.ai_conversation
        for drafts in (self.chat_drafts, self.quick_drafts):
            for scope in tuple(drafts):
                if scope[-1] != service.credential_generation(scope[1]):
                    del drafts[scope]

    def show_page(self, key, *, keep_scroll=False):
        if key == "tuning":
            key = "full_settings"
        if key == "behavior" and self.state.instance is None:
            key = "gallery"
        page_type = next(page for page_key, _, _, page in PAGES if page_key == key)
        self.page_key = key
        for name, button in self.nav.items():
            button.setChecked(name == key)
        if page_type is FullSettingsPage and isinstance(self.page, FullSettingsPage):
            self.page.sync()
            return
        if page_type is UpdatesFeedbackPage and isinstance(self.page, UpdatesFeedbackPage):
            self.page.sync()
            return
        if page_type is AIChatPage and isinstance(self.page, AIChatPage):
            self.page.sync()
            return
        position = self.scroll.verticalScrollBar().value() if keep_scroll else 0
        focus = self.focusWidget()
        focus_name = focus.objectName() if focus else ""
        if isinstance(self.page, AIChatPage):
            self.page.persist_drafts()
        old = self.scroll.takeWidget()
        if old:
            old.hide()
            old.deleteLater()
        self.page = page_type(self)
        self.scroll.setWidget(self.page)
        self.page.show()
        self.scroll.verticalScrollBar().setValue(position)
        if keep_scroll and focus_name:
            target = self.page.findChild(QWidget, focus_name)
            if target:
                target.setFocus(Qt.FocusReason.OtherFocusReason)

    def update_tuning_badge(self):
        count = self.tuning.overrides(self.tuning_target).count if self.tuning is not None else 0
        self.tuning_badge.setText(str(count))
        self.tuning_badge.setVisible(bool(count))
        self.nav["full_settings"].setAccessibleName(f"完全设置 · {count} 项自定义" if count else "完全设置")

    def update_update_badge(self):
        has_update = bool(self.updater is not None and self.updater.has_update)
        release = self.updater.snapshot.release if has_update else None
        pack_updates = set()
        for controller in (self.hd_packs, self.pet_store):
            if controller is not None:
                pack_updates.update(controller.updatable_pet_ids())
        modular_updates = 0
        for controller in (self.addon_packs, self.music_packs):
            if controller is not None:
                modular_updates += len(controller.updatable_keys())
        total_pack_updates = len(pack_updates) + modular_updates
        has_update = has_update or bool(total_pack_updates)
        self.update_badge.setText("新" if has_update else "")
        self.update_badge.setVisible(has_update)
        self.nav["updates_feedback"].setAccessibleName(
            f"更新与反馈 · 发现新版本 v{release.version}" if release is not None else (
                f"更新与反馈 · {total_pack_updates} 个资源包可更新" if total_pack_updates else "更新与反馈"
            )
        )

    def _services_changed(self):
        if self.feedback_pending is not None:
            result = self.feedback_client.snapshot
            if not result.submitting:
                submitted, self.feedback_pending = self.feedback_pending, None
                if not result.last_error and result.last_message and submitted == self.feedback_revision:
                    self.feedback_content = ""
                    if isinstance(self.page, UpdatesFeedbackPage):
                        self.page.content_edit.clear()
        self.update_update_badge()
        if isinstance(self.page, UpdatesFeedbackPage):
            self.page.sync()

    def _packs_changed(self):
        controller = self.sender()
        progress_key = (
            getattr(controller, "progress_pet_id", None)
            or getattr(controller, "progress_key", None)
            if controller is not None
            else None
        )
        if controller is not None and progress_key is not None:
            if isinstance(self.page, (GalleryPage, UpdatesFeedbackPage, ActionsPage)):
                self.page.update_progress(controller, progress_key)
            return
        self.update_update_badge()
        if isinstance(self.page, UpdatesFeedbackPage):
            self.page.sync()
        elif isinstance(self.page, GalleryPage) and controller is not self.music_packs:
            self.show_page("gallery", keep_scroll=True)
        elif isinstance(self.page, ActionsPage) and controller is self.music_packs:
            self.page.sync_music_catalog()

    def _wallpapers_changed(self):
        wallpapers = self.wallpapers
        if wallpapers is None:
            return
        if wallpapers.message:
            self.set_status(wallpapers.message)
        if isinstance(self.page, (GalleryPage, ActionsPage)):
            if (asset_id := wallpapers.progress_asset_id) is not None:
                self.page.update_wallpaper_progress(wallpapers, asset_id)
            else:
                self.show_page(self.page_key, keep_scroll=True)

    def _storage_changed(self):
        if self.storage_migration is None:
            return
        state = self.storage_migration.state
        storage_bar = getattr(self.page, "storage_bar", None)
        if storage_bar is not None:
            storage_bar.set_migrating(self.storage_migration.is_busy)
            if self.storage_migration.is_busy:
                self.set_status(state.message)
        if isinstance(self.page, DisplayPage):
            if state.phase in {"copying", "switching", "cleaning"}:
                self.page.sync_storage()
            else:
                self.show_page("display", keep_scroll=True)

    def _overrides_changed(self, pet_id):
        if pet_id == self.tuning_target:
            self.update_tuning_badge()
            if isinstance(self.page, FullSettingsPage):
                self.page.sync()

    @property
    def browsing(self):
        return self.browsing_pet_id

    def select_instance(self, instance_id):
        instance = self.state.app.instance_router.get(instance_id)
        if instance is None:
            return
        self.state = self.manager.state_for(instance_id)
        self.tuning_target = instance.pet_id
        if not isinstance(self.page, AIChatPage):
            self.chat_pet_id = instance.pet_id
        self.refresh()
        if isinstance(self.page, AIChatPage):
            self.page.select_pet(instance.pet_id)
        self.manager._remember(self)

    def browse(self, pet_id, *, keep_scroll=True):
        self.browsing_pet_id = pet_id
        self.show_page("gallery", keep_scroll=keep_scroll)

    def browse_store(self, pet_id):
        if self.pet_store.entry_for(pet_id) is not None:
            self.browse(pet_id, keep_scroll=False)
            return
        if not self.pet_store.catalog_loaded or self.pet_store.catalog_error:
            self.pet_store.refresh_catalog()
        if self.page.store_heading is not None:
            self.scroll.ensureWidgetVisible(self.page.store_heading)
        else:
            self.set_status("云端商店暂无可下载的灵伴。")

    def toggle_issues(self):
        self.show_issues = not self.show_issues
        self.show_page("gallery", keep_scroll=True)

    def choose_category(self, category):
        self.category = category
        self.selected_action = None
        self.show_page("actions", keep_scroll=True)

    def choose_music_category(self, category):
        self.music_category = category
        self.show_page("actions", keep_scroll=True)

    def choose_action_scope(self, scope):
        all_forms = scope == "all"
        if self.all_forms != all_forms:
            self.all_forms = all_forms
            self.show_page("actions", keep_scroll=True)

    def set_status(self, message):
        self.status.setText(message)
        self.status.setVisible(bool(message))

    def sync_direction(self):
        if isinstance(self.page, ActionsPage):
            self.page.sync_direction()

    def sync_hook(self):
        if isinstance(self.page, BehaviorPage):
            self.page.sync_hook()

    def closeEvent(self, event):
        if isinstance(self.page, AIChatPage):
            self.page.discard_typed_key()
        self.disconnect(self._chat_scope_connection)
        if self.tuning is not None:
            try:
                self.tuning.petOverridesChanged.disconnect(self._overrides_changed)
            except (RuntimeError, TypeError):
                pass
            self.tuning.flush()
        if self.updater is not None:
            try:
                self.updater.stateChanged.disconnect(self._services_changed)
            except (RuntimeError, TypeError):
                pass
        if self.feedback_client is not None:
            try:
                self.feedback_client.stateChanged.disconnect(self._services_changed)
            except (RuntimeError, TypeError):
                pass
        if self.hd_packs is not None:
            try:
                self.hd_packs.stateChanged.disconnect(self._packs_changed)
            except (RuntimeError, TypeError):
                pass
        if self.pet_store is not None:
            try:
                self.pet_store.stateChanged.disconnect(self._packs_changed)
            except (RuntimeError, TypeError):
                pass
        if self.addon_packs is not None:
            try:
                self.addon_packs.stateChanged.disconnect(self._packs_changed)
            except (RuntimeError, TypeError):
                pass
        if self.music_packs is not None:
            try:
                self.music_packs.stateChanged.disconnect(self._packs_changed)
            except (RuntimeError, TypeError):
                pass
        if self.wallpapers is not None:
            try:
                self.wallpapers.stateChanged.disconnect(self._wallpapers_changed)
            except (RuntimeError, TypeError):
                pass
        if self.storage_migration is not None:
            try:
                self.storage_migration.stateChanged.disconnect(self._storage_changed)
            except (RuntimeError, TypeError):
                pass
        self.dismissed.emit()
        super().closeEvent(event)
