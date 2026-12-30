"""The companion gallery and control-room pages."""

import sys
from time import monotonic

from PySide6.QtCore import QSignalBlocker, QTimer, QRect, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter
from PySide6.QtWidgets import (
    QComboBox, QFrame, QGridLayout, QListWidget, QListWidgetItem, QProgressBar, QSizePolicy, QSlider, QStyle,
    QStyledItemDelegate, QStyleOptionViewItem, QWidget,
)

from ..menu_controller import SHOWCASE_DESCRIPTION, VIDEO_DECODE_OPTIONS, MenuCommand
from ..models import ActionRole
from ..pet_store_service import CloudPetEntry
from ..product import PRODUCT_NAME, PRODUCT_VERSION
from ..resource_locator import resource_path
from ..resource_monitor import (
    format_backend_label,
    format_memory_bytes,
)
from ..storage_service import format_storage_size, format_usage_total
from ..update_service import format_size
from .gaze_compass import GazeCompassWidget
from .icons import icon
from .state import FORM_SWITCH_MODES, INTENSITIES, SCALE_MAX, SCALE_MIN, SCALES, SPEEDS, capabilities
from .theme import THEME_OPTIONS
from .widgets import (
    CENTER, LEFT, TIER_NAMES, ElidedLabel, FigurePlate, FlowLayout, PetChoiceButton, ScaleControl, SegmentedPill,
    SpiritPillButton, ToggleSwitch, _plain_tooltip, column, label, row, set_label_role, surface, tier_tooltip,
)


class DownloadProgress(QWidget):
    """Keep status and percentage readable on the card, outside the filled track."""

    def __init__(self, name):
        super().__init__()
        layout = column(self, gap=3)
        header = row()
        self.title = label("", wrap=True)
        self.percent = label("")
        self.percent.setObjectName(f"{name}Percent")
        header.addWidget(self.title, 1)
        header.addWidget(self.percent)
        layout.addLayout(header)
        self.bar = QProgressBar()
        self.bar.setObjectName(name)
        self.bar.setTextVisible(False)
        layout.addWidget(self.bar)
        self.details = label("", "caption", wrap=True)
        layout.addWidget(self.details)

    def sync(self, task, subject):
        downloading = task.phase == "downloading"
        known = downloading and (task.bytes_total or 0) > 0
        operation = "正在更新" if getattr(task, "is_update", False) else "正在下载"
        self.title.setText(f"{operation}{subject}" if downloading else f"正在安装{subject}")
        self.bar.setAccessibleName(self.title.text())
        if known:
            value = max(0, min(100, task.bytes_downloaded * 100 // task.bytes_total))
            self.bar.setRange(0, 100)
            self.bar.setValue(value)
            self.percent.setText(f"{value}%")
        else:
            self.bar.setRange(0, 0)
            self.percent.clear()
        self.percent.setVisible(known)
        if downloading:
            details = f"已下载 {format_size(task.bytes_downloaded) or '0 B'}"
            if known:
                details += f" / {format_size(task.bytes_total)}"
        else:
            details = task.message
        self.details.setText(details)
        self.details.setVisible(bool(details))


class HubPage(QWidget):
    def __init__(self, hub, title):
        super().__init__()
        self.hub, self.state, self.theme = hub, hub.state, hub.theme
        self._progress_widgets = {}
        self._wallpaper_buttons = {}
        self.setObjectName("page")
        self.body = column(self, 21, 13)
        self.head = row(gap=6)
        self.head.addWidget(label(title, "title"), 1)
        self.body.addLayout(self.head)

    def button(self, text, command, *, name="", symbol="", role="", checked=None, elide=False,
               confirm_text=None, confirm_key=None):
        callback = command if callable(command) else lambda: self.hub.run(command)
        cmd_kind = getattr(command, "kind", None)
        destructive_delete = cmd_kind in {
            "hd_pack_remove", "store_remove_variant", "store_remove_pet",
            "addon_pack_remove", "music_pack_remove", "music_remove",
        }
        if confirm_text is None:
            if destructive_delete:
                confirm_text = "确认删除？"
            elif cmd_kind == "reset_storage_directory":
                confirm_text = "再点恢复"
        needs_confirm = bool(confirm_text)
        b = SpiritPillButton(text, None if needs_confirm else callback, name=name, role=role, checked=checked,
                             symbol=symbol, theme=self.theme, elide=elide)
        if text:
            b.setAccessibleName(text)
        if needs_confirm:
            key = confirm_key or name or f"{type(self).__name__}:{cmd_kind}:{text}"
            self.hub.arm_store.bind(b, key, callback, confirm_text=confirm_text)
        return b

    def cancel_task(self, controller, pet_id, tier):
        if controller is self.hub.pet_store:
            controller.cancel_download(pet_id, tier)
        else:
            controller.cancel_download(pet_id)

    def track_progress(self, controller, pet_id, tier, layout, name):
        key = controller, pet_id, tier
        progress = self._progress_widgets.get(key)
        previous = self.hub.page
        if progress is None and previous is not self and type(previous) is type(self):
            # Same page rebuilt on a structural change. Move only matching
            # tasks before deferred deletion of the previous page.
            progress = previous._progress_widgets.pop(key, None)
        if progress is None:
            progress = DownloadProgress(name)
        else:
            progress.bar.setObjectName(name)
            progress.percent.setObjectName(f"{name}Percent")
        layout.addWidget(progress)
        self._progress_widgets[key] = progress
        self.update_progress(controller, pet_id)

    def update_progress(self, controller, pet_id):
        task_fn = getattr(controller, "task_for_key", None)
        if callable(task_fn):
            task = task_fn(pet_id)
            tier = "modular"
        else:
            task = controller.task_for(pet_id)
            tier = getattr(task, "tier", "hd")
        progress = self._progress_widgets.get((controller, pet_id, tier))
        if progress is not None:
            if tier == "modular":
                subject = "音乐包" if controller is self.hub.music_packs else "扩展包"
            else:
                subject = f"{TIER_NAMES[tier]}资源包"
            progress.sync(task, subject)

    def add_wallpaper_buttons(self, layout, pet_id, page):
        wallpapers = self.hub.wallpapers
        if wallpapers is None:
            return
        assets = wallpapers.catalog.for_pet(pet_id)
        for asset in assets:
            title = "下载壁纸" if len(assets) == 1 else asset.title
            name = f"{page}Wallpaper_{pet_id if len(assets) == 1 else asset.id}"
            button = self.button(title, MenuCommand("download_wallpaper_asset", asset.id), name=name, symbol="download")
            tip = f"{asset.title}（{asset.resolution} · {format_size(asset.size_bytes)}）"
            button.setToolTip(tip)
            button.setAccessibleDescription(tip)
            self._wallpaper_buttons[asset.id] = button
            button.setEnabled(not wallpapers.download_busy)
            if wallpapers.active_asset_id == asset.id:
                self.update_wallpaper_progress(wallpapers, asset.id)
            layout.addWidget(button)
            if sys.platform == "win32":
                apply = self.button("设为桌面壁纸", MenuCommand("set_wallpaper_asset", asset.id),
                                    name=f"{page}SetWallpaper_{asset.id}")
                apply.setToolTip(f"将「{asset.title}」设为桌面壁纸。若 Wallpaper Engine 正在显示动态壁纸，将停止其播放。")
                apply.setEnabled(not wallpapers.download_busy)
                layout.addWidget(apply)

    def update_wallpaper_progress(self, controller, asset_id):
        button = self._wallpaper_buttons.get(asset_id)
        if button is not None:
            percent = controller.progress_percent
            text = f"壁纸下载中… {percent}%" if percent is not None else "壁纸下载中…"
            button.setText(text)
            button.setAccessibleName(text)

    def group(self, title, *, gap=6, accessory=None):
        frame = surface()
        layout = column(frame, 11, gap)
        heading = row()
        heading.addWidget(ElidedLabel(title, "heading"), 1)
        if accessory is not None:
            heading.addWidget(accessory)
        layout.addLayout(heading)
        return frame, layout

    def setting(self, layout, title, summary, key, *, enabled=None, callback=None):
        bar = row()
        words = column(gap=2)
        words.addWidget(label(title))
        if summary:
            words.addWidget(label(summary, "caption", wrap=True))
        bar.addLayout(words, 1)
        if enabled is None:
            enabled = getattr(self.state.settings, key)
        if callback is None:
            callback = lambda: self.hub.run(self.state.toggle_command(key))
        switch = ToggleSwitch(title, enabled, self.theme, callback)
        switch.setObjectName(key)
        switch.setAccessibleDescription(summary)
        bar.addWidget(switch)
        layout.addLayout(bar)
        return switch

    def segments(self, layout, key, options, current, *, enabled=True):
        widget = SegmentedPill(options, current, lambda v: self.hub.run(MenuCommand(key, v)), key=key)
        widget.setEnabled(enabled)
        layout.addWidget(widget)
        return widget


class GalleryPage(HubPage):
    def __init__(self, hub):
        super().__init__(hub, "灵伴馆")
        s = self.state
        self.store = hub.pet_store
        self._cards = {}
        self._cloud_entries = {}
        self._exhibit_plate = None
        self._exhibit_id = None
        self.store_heading = None
        self.head.addWidget(self.button("刷新" if self.store is not None else "重新扫描", self._refresh,
                                        name="rescan", symbol="restore", role="quiet"))
        self.head.addWidget(self.button("存储设置", hub.open_storage_settings,
                                        name="galleryStorageLink", symbol="folder", role="quiet"))
        self.head.addWidget(self.button("打开灵伴目录", MenuCommand("open_pets_directory"), symbol="folder", role="quiet"))

        missing = getattr(s.app, "_migrated_missing_pet_id", None)
        if self.store is not None and missing:
            self._add_migration_banner(missing)

        pet = s.snapshot.by_id(hub.browsing)
        entry = self.store.entry_for(hub.browsing) if self.store is not None and pet is None else None
        if self.store is not None and pet is None and entry is None:
            task = self.store.task_for(hub.browsing)
            if task.phase in {"downloading", "extracting"}:
                entry = CloudPetEntry(hub.browsing, task.display_name or hub.browsing)
        if entry is None and pet is None and s.snapshot.pets:
            pet = s.snapshot.by_id(s.pet_id) or s.snapshot.pets[0]
            hub.browsing_pet_id = pet.pet_id
        self._install_sig = self._compute_install_sig()
        self._updates, self._tiers, self._extensions = self._install_sig
        if entry is not None:
            self._add_cloud_exhibit(entry)
        elif pet is not None:
            self._add_local_exhibit(pet)

        local_ids = {item.pet_id for item in s.snapshot.pets}
        collection = row()
        collection.addWidget(label("已收录的灵伴", "heading"), 1)
        collection.addWidget(label(f"{len(local_ids)} 只", "caption"))
        self.body.addLayout(collection)
        self._add_pet_grid(s.snapshot.pets)
        if s.snapshot.issues:
            diagnostic = self.button(f"{len(s.snapshot.issues)} 个无效灵伴包　{'收起' if hub.show_issues else '查看原因'}",
                                     hub.toggle_issues, name="issues", symbol="info", role="warningAction")
            self.body.addWidget(diagnostic)
            if hub.show_issues:
                for issue in s.snapshot.issues:
                    self.body.addWidget(label(f"{issue.pet_directory.name} · {issue.message}", "warning", wrap=True))
        if self.store is not None:
            self._add_store_section(tuple(item for item in self.store.catalog if item.pet_id not in local_ids))
        self._more_pets = None
        if len(local_ids) <= 1:
            self._more_pets = label("更多灵伴可放入灵伴目录，或点击右上角“刷新”查看云端灵伴。", "caption", wrap=True)
            self.body.addWidget(self._more_pets)
        self._store_status = None
        self._sync_store_status()
        self.body.addStretch()
        self._tasks = self._task_states()
        self._struct_sig = self._compute_struct_sig()

    @staticmethod
    def _task_sig(task):
        return (task.phase, getattr(task, "tier", None), task.message if task.phase == "error" else "")

    def _task_states(self):
        store, hd, addons = self.store, self.hub.hd_packs, self.hub.addon_packs
        target = self.hub.browsing
        return (
            tuple((key, self._task_sig(task)) for key, task in store.tasks.items()) if store else (),
            self._task_sig(hd.task_for(target)) if hd else None,
            tuple((entry.key, self._task_sig(addons.task_for_key(entry.key)))
                  for entry, _, _ in self._extensions) if addons else (),
        )

    def tasks_changed(self):
        return self._tasks != self._task_states()

    def _compute_struct_sig(self):
        s = self.state
        store, hd, addons = self.store, self.hub.hd_packs, self.hub.addon_packs
        target = self.hub.browsing
        return (
            self.hub.theme,
            s.instance_id,
            s.pet_id,
            target,
            store.catalog if store else None,
            hd.catalog if hd else None,
            tuple(entry for entry in addons.catalog if entry.pet_id == target) if addons else (),
            s.snapshot.pets,
            s.snapshot.issues,
            tuple((p.instance_id, p.pet_id) for p in s.app.instances.values()),
            self.hub.show_issues,
            getattr(s.app, "_migrated_missing_pet_id", None),
        )

    def _compute_install_sig(self):
        # Receipts can change even when the catalog and snapshot are identical.
        store, hd, addons = self.store, self.hub.hd_packs, self.hub.addon_packs
        target = self.hub.browsing
        updates = {pet.pet_id: self._pack_updates(pet) for pet in self.state.snapshot.pets}
        if self.state.snapshot.by_id(target) is None:
            return updates, (), ()
        tiers = (store is not None and store.is_standard_installed(target),
                 store is not None and store.is_hd_installed(target),
                 store is not None and store.is_uhd_installed(target),
                 hd is not None and hd.is_installed(target))
        extensions = tuple((entry, addons.is_installed(target, entry.addon_id), addons.has_update(entry))
                           for entry in addons.entries_for_pet(target)) if addons else ()
        return updates, tiers, extensions

    def refresh_previews(self, pet_ids=None):
        changed = False
        for pet_id in self._cards if pet_ids is None else pet_ids:
            card = self._cards.get(pet_id)
            if card is None:
                continue
            entry = self._cloud_entries.get(pet_id)
            preview = self.store.preview_for(pet_id) if entry else self.state.preview(pet_id)
            if card.preview is preview:
                continue
            card.set_preview(preview)
            if pet_id == self._exhibit_id:
                self._exhibit_plate.theme = (self.state.cloud_theme(entry.accent_color, preview)
                                             if entry else self.state.theme(pet_id))
                self._exhibit_plate.set_preview(preview)
            changed = True
        return changed

    def sync(self):
        if self.tasks_changed() or self._compute_struct_sig() != self._struct_sig:
            return False
        self._sync_store_status()
        self.refresh_previews()
        return True

    def sync_packs(self, *, store_only):
        """Return whether the page is current and whether only portraits changed."""
        if self.tasks_changed() or self._compute_struct_sig() != self._struct_sig:
            return False, False
        status_changed = self._sync_store_status()
        if self.refresh_previews() and store_only and not status_changed:
            return True, True
        return self._compute_install_sig() == self._install_sig, False

    def _refresh(self):
        self.hub.run(MenuCommand("refresh_pets"))
        if self.hub.wallpapers is not None:
            self.hub.wallpapers.refresh_catalog()
        if self.store is not None:
            self.store.refresh_catalog()
        if self.hub.hd_packs is not None:
            self.hub.hd_packs.refresh_catalog()
        if getattr(self.hub, "addon_packs", None) is not None:
            self.hub.addon_packs.refresh_catalog()
        if getattr(self.hub, "music_packs", None) is not None:
            self.hub.music_packs.refresh_catalog()

    def _add_migration_banner(self, pet_id):
        entry = self.store.entry_for(pet_id)
        name = entry.display_name if entry is not None else pet_id
        frame = surface()
        banner = row(frame, 8)
        banner.setContentsMargins(11, 8, 11, 8)
        banner.addWidget(label(f"上次使用的灵伴「{name}」未在本地找到，可以前往云端商店查找。",
                               "warning", wrap=True), 1)
        banner.addWidget(self.button("浏览云端灵伴", lambda: self.hub.browse_store(pet_id),
                                     name="galleryBrowseMigration", role="primary"))
        banner.addWidget(self.button("知道了", MenuCommand("store_dismiss_migration"),
                                     name="galleryDismissMigration", role="quiet"))
        self.body.addWidget(frame)

    def _exhibit(self, pet, preview, theme, subtitle, tags, *, badge=""):
        exhibit = surface()
        exhibit.setObjectName("exhibit")
        exhibit.setMinimumHeight(244)
        plate = row(exhibit, 15)
        plate.setContentsMargins(11, 11, 15, 11)
        self._exhibit_id = pet.pet_id
        self._exhibit_plate = FigurePlate(preview, pet.display_name, theme)
        plate.addWidget(self._exhibit_plate, 2)
        bio = column(gap=7)
        content = column(gap=7)
        bio.addStretch()
        bio.addLayout(content)
        bio.addStretch()
        if subtitle:
            content.addWidget(label(subtitle, "accent", wrap=True))
        title_line = row(gap=8)
        title_line.addWidget(label(pet.display_name, "name", wrap=True))
        if badge:
            badge_lbl = label(badge, "tag")
            badge_lbl.setObjectName("exhibitStatusBadge")
            title_line.addWidget(badge_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        title_line.addStretch()
        content.addLayout(title_line)
        description = label(pet.description, wrap=True)
        description.setObjectName("biography")
        content.addWidget(description)
        if tags:
            facts = FlowLayout()
            for tag in tags:
                facts.addWidget(label(tag, "tag"))
            content.addLayout(facts)
        plate.addLayout(bio, 3)
        self.body.addWidget(exhibit)
        return content

    def _pack_updates(self, pet):
        store = self.store
        hd_packs = self.hub.hd_packs
        uhd_update = store is not None and store.has_update(pet.pet_id, "uhd")
        hd_update = (store is not None and store.has_update(pet.pet_id, "hd")) or (
            hd_packs is not None and hd_packs.has_update(pet.pet_id)
        )
        std_update = not pet.is_bundled and store is not None and store.has_update(pet.pet_id, "standard")
        return uhd_update, hd_update, std_update

    def _add_local_exhibit(self, pet):
        s = self.state
        pet_id = pet.pet_id
        store = self.store
        hd_packs = self.hub.hd_packs
        entry = store.entry_for(pet_id) if store is not None else None
        variants = entry.variants if entry is not None else {}
        store_standard, store_hd, store_uhd, legacy_hd = self._tiers
        standard = pet.is_bundled or pet.pack_tier == "standard" or store_standard
        installed_hd = pet.pack_tier == "hd" or store_hd or legacy_hd
        installed_uhd = pet.pack_tier == "uhd" or store_uhd
        uhd_update, hd_update, std_update = self._updates[pet_id]
        tags = capabilities(pet)
        if installed_uhd and not standard and not installed_hd and "母带" not in tags:
            tags += ("母带",)
        elif installed_hd and not standard and "原画" not in tags:
            tags += ("原画",)
        if uhd_update or hd_update or std_update:
            tags += ("有新版",)
        live = s.instance_for_pet(pet_id)
        badge = "当前控制中" if (s.instance is not None and s.pet_id == pet_id) else (
            "桌面使用中" if live is not None else ""
        )
        bio = self._exhibit(pet, s.preview(pet_id), s.theme(pet_id), "", tags, badge=badge)
        actions = FlowLayout(spacing=8)
        bio.addLayout(actions)

        if live is None:
            actions.addWidget(self.button("召唤到桌面", MenuCommand("summon_pet", pet_id),
                                          name="summonPet" if s.instance else "usePet", role="primary"))
        else:
            actions.addWidget(self.button("召唤到前台", MenuCommand("focus_instance", instance_id=live.instance_id),
                                          name="focusPet", role="primary"))
            actions.addWidget(self.button("收回桌面", MenuCommand("close_instance", instance_id=live.instance_id),
                                          name="dismissPet"))
        if s.instance is not None and s.pet_id != pet_id:
            actions.addWidget(self.button("替换当前灵伴", MenuCommand("pet", pet_id), name="usePet", role="quiet"))

        store_task = store.tasks.get(pet_id) if store is not None else None
        hd_task = hd_packs.task_for(pet_id) if hd_packs is not None else None
        store_busy = self._add_download_progress(bio, store_task, store, pet_id, "galleryHd")
        hd_busy = self._add_download_progress(bio, hd_task, hd_packs, pet_id, "galleryLegacy" if store_busy else "galleryHd")
        if store_busy or hd_busy:
            return

        if (uhd_update or not installed_uhd) and "uhd" in variants:
            self._add_uhd_action(
                actions, pet_id, variants["uhd"], lambda: store.download_variant(pet_id, "uhd"),
                update=installed_uhd,
            )
        if hd_update or not installed_hd:
            if "hd" in variants:
                self._add_hd_action(
                    actions, pet_id, variants["hd"], lambda: store.download_variant(pet_id, "hd"),
                    update=installed_hd,
                )
            elif hd_packs is not None and (hd_entry := hd_packs.entry_for(pet_id)) is not None:
                self._add_hd_action(
                    actions, pet_id, hd_entry, lambda: hd_packs.download_pack(pet_id), update=installed_hd,
                )
        if standard and std_update:
            btn = self.button(
                "更新轻享", lambda: store.download_variant(pet_id, "standard"),
                name=f"galleryStandardUpdate_{pet_id}", role="" if (uhd_update or hd_update) else "primary",
                symbol="download",
            )
            tip = tier_tooltip(
                "standard", variants["standard"], installed=True, active=pet.pack_tier == "standard",
                has_update=True, action_hint="点击更新轻享资源包", size_formatter=format_size,
            )
            btn.setToolTip(tip)
            btn.setAccessibleDescription(tip)
            actions.addWidget(btn)

        installed_tiers = []
        tier_entries = {
            "default": variants.get("standard"),
            "hd": variants.get("hd") or (hd_packs.entry_for(pet_id) if hd_packs is not None else None),
            "uhd": variants.get("uhd"),
        }
        if standard:
            installed_tiers.append(("default", "轻享"))
        if installed_hd:
            installed_tiers.append(("hd", "原画"))
        if installed_uhd:
            installed_tiers.append(("uhd", "母带"))

        if standard and not pet.is_bundled:
            remove_std = self.button(
                "删除轻享", MenuCommand("store_remove_variant", "standard", pet_id),
                name=f"galleryStandardRemove_{pet_id}", role="quiet",
            )
            std_bytes = store.installed_size_bytes(pet_id, "standard") if store is not None else 0
            std_tip = tier_tooltip(
                "standard", tier_entries["default"], installed=True, active=pet.pack_tier == "standard",
                local_bytes=std_bytes, action_hint="点击两次确认删除本地轻享资源包", size_formatter=format_size,
            )
            remove_std.setToolTip(std_tip)
            remove_std.setAccessibleDescription(std_tip)
            actions.addWidget(remove_std)
        if len(installed_tiers) >= 2:
            if installed_uhd:
                remove_uhd = self.button(
                    "删除母带", MenuCommand("store_remove_variant", "uhd", pet_id),
                    name=f"galleryUhdRemove_{pet_id}", role="quiet",
                )
                uhd_bytes = store.installed_size_bytes(pet_id, "uhd") if store_uhd else 0
                uhd_tip = tier_tooltip(
                    "uhd", tier_entries["uhd"], installed=True, active=pet.pack_tier == "uhd",
                    local_bytes=uhd_bytes, action_hint="点击两次确认删除本地母带资源包", size_formatter=format_size,
                )
                remove_uhd.setToolTip(uhd_tip)
                remove_uhd.setAccessibleDescription(uhd_tip)
                actions.addWidget(remove_uhd)
            if installed_hd:
                command = MenuCommand("store_remove_variant", "hd", pet_id) if store_hd else MenuCommand(
                    "hd_pack_remove", target=pet_id,
                )
                remove = self.button("删除原画", command, name=f"galleryHdRemove_{pet_id}", role="quiet")
                hd_bytes = (
                    store.installed_size_bytes(pet_id, "hd")
                    if store_hd
                    else (hd_packs.installed_size_bytes(pet_id) if hd_packs is not None else 0)
                )
                hd_tip = tier_tooltip(
                    "hd", tier_entries["hd"], installed=True, active=pet.pack_tier == "hd",
                    local_bytes=hd_bytes, action_hint="点击两次确认删除本地原画资源包", size_formatter=format_size,
                )
                remove.setToolTip(hd_tip)
                remove.setAccessibleDescription(hd_tip)
                actions.addWidget(remove)
            active_mode = (
                "uhd" if pet.pack_tier == "uhd" else ("hd" if pet.is_hd_pack else "default")
            )
            mode_tips = {}
            for mode_key, _ in installed_tiers:
                t_key = "standard" if mode_key == "default" else mode_key
                local_bytes = 0
                if t_key == "uhd" and store_uhd:
                    local_bytes = store.installed_size_bytes(pet_id, "uhd")
                elif t_key == "hd":
                    local_bytes = (
                        store.installed_size_bytes(pet_id, "hd")
                        if store_hd
                        else (hd_packs.installed_size_bytes(pet_id) if hd_packs is not None else 0)
                    )
                elif t_key == "standard" and store is not None and store.is_standard_installed(pet_id):
                    local_bytes = store.installed_size_bytes(pet_id, "standard")
                mode_tips[mode_key] = tier_tooltip(
                    t_key,
                    tier_entries.get(mode_key),
                    installed=True,
                    active=active_mode == mode_key,
                    local_bytes=local_bytes,
                    action_hint="当前正在使用" if active_mode == mode_key else f"点击切换至{TIER_NAMES[t_key]}",
                    size_formatter=format_size,
                )
            self._add_tier_mode(bio, pet_id, tuple(installed_tiers), active_mode, tooltips=mode_tips)
        if not standard and "standard" in variants:
            actions.addWidget(self._store_download_button(pet_id, "standard", variants["standard"], "下载轻享"))

        if store is not None and not pet.is_bundled:
            uninstall = self.button("卸载", MenuCommand("store_remove_pet", target=pet_id),
                                    name=f"galleryUninstallPet_{pet_id}", role="quiet")
            uninstall.setToolTip(f"卸载本地灵伴「{pet.display_name}」及全部已下载档位（点击两次确认）")
            actions.addWidget(uninstall)
        self.add_wallpaper_buttons(actions, pet_id, "gallery")
        self._add_pet_addon_controls(bio, actions, pet_id)
        self._add_download_error(bio, store_task)
        self._add_download_error(bio, hd_task)

    def _add_pet_addon_controls(self, bio, actions, pet_id):
        addon_ctrl = getattr(self.hub, "addon_packs", None)
        if addon_ctrl is None:
            return
        for entry, installed, has_update in self._extensions:
            task = addon_ctrl.task_for(pet_id, entry.addon_id)
            if task.phase in {"downloading", "extracting"}:
                dl_row = row(gap=6)
                self.track_progress(addon_ctrl, entry.key, "modular", dl_row,
                                    f"galleryAddonProgress_{pet_id}_{entry.addon_id}")
                if task.phase == "downloading":
                    dl_row.addWidget(self.button(
                        "取消",
                        lambda p=pet_id, a=entry.addon_id: addon_ctrl.cancel_download(p, a),
                        name=f"galleryAddonCancel_{pet_id}_{entry.addon_id}",
                        role="quiet",
                    ))
                bio.addLayout(dl_row)
                continue
            size_text = format_size(entry.size_bytes) if entry.size_bytes else ""
            addon_tip_parts = [entry.display_name]
            if entry.action_count:
                addon_tip_parts.append(f"{entry.action_count} 个动作")
            if entry.resolution:
                addon_tip_parts.append(entry.resolution)
            if size_text:
                addon_tip_parts.append(size_text)
            addon_tip = " · ".join(addon_tip_parts)
            if entry.description:
                addon_tip += f"\n{entry.description}"
            if installed:
                if has_update and entry.download_url:
                    btn = self.button(
                        "更新扩展",
                        lambda p=pet_id, a=entry.addon_id: addon_ctrl.start_download(p, a),
                        name=f"galleryAddonUpdate_{pet_id}_{entry.addon_id}",
                        symbol="download",
                        role="primary",
                    )
                    btn.setToolTip(f"{addon_tip}\n点击更新扩展包")
                    actions.addWidget(btn)
                rm_btn = self.button(
                    "删除扩展",
                    MenuCommand("addon_pack_remove", entry.addon_id, pet_id),
                    name=f"galleryAddonRemove_{pet_id}_{entry.addon_id}",
                    role="quiet",
                )
                rm_btn.setToolTip(f"{addon_tip}\n点击两次确认删除")
                actions.addWidget(rm_btn)
            elif entry.download_url:
                btn = self.button(
                    "下载扩展",
                    lambda p=pet_id, a=entry.addon_id: addon_ctrl.start_download(p, a),
                    name=f"galleryAddonDownload_{pet_id}_{entry.addon_id}",
                    symbol="download",
                )
                btn.setToolTip(f"{addon_tip}\n点击下载并安装")
                actions.addWidget(btn)
            if task.phase == "error" and task.message:
                bio.addWidget(label(task.message, "warning", wrap=True))

    def _add_tier_mode(self, bio, pet_id, options, current_mode, *, tooltips=None):
        switch_row = row(gap=6)
        switch_row.addWidget(label("资源档位", "caption"))
        switch_row.addWidget(SegmentedPill(
            options,
            current_mode,
            lambda mode: self.hub.run(
                MenuCommand("pack_tier_mode", "standard" if mode == "default" else mode, pet_id)
            ),
            key=f"gallery_hd_mode_{pet_id}",
            tooltips=tooltips,
        ), 1)
        bio.addLayout(switch_row)

    def _add_uhd_action(self, actions, pet_id, variant, download, *, update=False):
        title = "更新母带" if update else "下载母带"
        action = "Update" if update else "Download"
        btn = self.button(title, download, name=f"galleryUhd{action}_{pet_id}", symbol="download",
                          role="primary" if update else "")
        tip = tier_tooltip(
            "uhd", variant, installed=update, has_update=update,
            action_hint="点击更新母带资源包" if update else "点击下载母带资源包",
            size_formatter=format_size,
        )
        btn.setToolTip(tip)
        btn.setAccessibleDescription(tip)
        actions.addWidget(btn)

    def _add_hd_action(self, actions, pet_id, variant, download, *, update=False):
        title = "更新原画" if update else "下载原画"
        action = "Update" if update else "Download"
        btn = self.button(title, download, name=f"galleryHd{action}_{pet_id}", symbol="download",
                          role="primary" if update else "")
        tip = tier_tooltip(
            "hd", variant, installed=update, has_update=update,
            action_hint="点击更新原画资源包" if update else "点击下载原画资源包",
            size_formatter=format_size,
        )
        btn.setToolTip(tip)
        btn.setAccessibleDescription(tip)
        actions.addWidget(btn)

    def _add_cloud_exhibit(self, entry):
        pet_id = entry.pet_id
        store = self.store
        preview = store.preview_for(pet_id)
        bio = self._exhibit(entry, preview, self.state.cloud_theme(entry.accent_color, preview),
                            "云端灵伴 · 悬停按钮查看各档规格", entry.tags)
        task = store.tasks.get(pet_id)
        if self._add_download_progress(bio, task, store, pet_id, "galleryStore"):
            return
        actions = FlowLayout(spacing=8)
        bio.addLayout(actions)
        standard = entry.variants.get("standard")
        hd = entry.variants.get("hd")
        uhd = entry.variants.get("uhd")
        if standard is not None:
            actions.addWidget(self._store_download_button(
                pet_id, "standard", standard, "下载轻享", primary=hd is None and uhd is None,
            ))
        if hd is not None:
            actions.addWidget(self._store_download_button(
                pet_id, "hd", hd, "下载原画", primary=True,
            ))
        if uhd is not None:
            actions.addWidget(self._store_download_button(
                pet_id, "uhd", uhd, "下载母带", primary=hd is None,
            ))
        self.add_wallpaper_buttons(actions, pet_id, "gallery")
        self._add_download_error(bio, task)

    def _store_download_button(self, pet_id, tier, variant, title, *, primary=False):
        suffix = {"uhd": "Uhd", "hd": "Hd", "standard": "Std"}.get(tier, "Std")
        btn = self.button(title, lambda: self.store.download_variant(pet_id, tier),
                          name=f"galleryStoreDownload{suffix}_{pet_id}", symbol="download",
                          role="primary" if primary else "")
        tip = tier_tooltip(
            tier, variant, installed=False,
            action_hint=f"点击下载{TIER_NAMES.get(tier, tier)}资源包",
            size_formatter=format_size,
        )
        btn.setToolTip(tip)
        btn.setAccessibleDescription(tip)
        return btn

    def _add_download_progress(self, bio, task, controller, pet_id, prefix):
        if task is None or task.phase not in {"downloading", "extracting"}:
            return False
        dl_row = row(gap=6)
        self.track_progress(controller, pet_id, getattr(task, "tier", "hd"), dl_row, f"{prefix}Progress")
        dl_row.addWidget(self.button("取消", lambda: self.cancel_task(controller, pet_id, getattr(task, "tier", "hd")),
                                     name=f"{prefix}Cancel", role="quiet"))
        bio.addLayout(dl_row)
        return True

    def _add_download_error(self, bio, task):
        if task is not None and task.phase == "error" and task.message:
            bio.addWidget(label(task.message, "warning", wrap=True))

    def _add_store_section(self, entries):
        store = self.store
        heading = row()
        self._store_title = label("云端灵伴商店", "heading")
        heading.addWidget(self._store_title, 1)
        self._retry_store = self.button("重试连接", store.refresh_catalog, name="galleryStoreRetry",
                                        symbol="restore", role="quiet")
        heading.addWidget(self._retry_store)
        self.body.addLayout(heading)
        self._store_caption = label("", "caption", wrap=True)
        self.body.addWidget(self._store_caption)
        if entries:
            self._add_pet_grid(entries, cloud=True)

    def _sync_store_status(self):
        store = self.store
        if store is None:
            return False
        status = store.catalog_loading, store.catalog_error, store.catalog_loaded
        if status == self._store_status:
            return False
        self._store_status = status
        loading, error, _ = status
        count = len(self._cloud_entries)
        visible = bool(count or loading or error)
        self.store_heading = self._store_title if visible else None
        self._store_title.setVisible(visible)
        self._retry_store.setVisible(bool(error and not loading))
        self._store_caption.setVisible(visible)
        set_label_role(self._store_caption, "warning" if error and not loading else "caption")
        self._store_caption.setText("加载中…" if loading else error or f"{count} 只 · 可按需下载，不占安装包体积")
        if self._more_pets is not None:
            self._more_pets.setVisible(not (visible or store.catalog))
        return True

    def _add_pet_grid(self, entries, *, cloud=False):
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(6)
        for i, item in enumerate(entries):
            pet_id = item.pet_id
            selected = pet_id == self.hub.browsing
            if cloud:
                preview = self.store.preview_for(pet_id)
                task = self.store.tasks.get(pet_id)
                size = min((variant.size_bytes for variant in item.variants.values() if variant.size_bytes), default=0)
                if task is not None and task.phase in {"downloading", "extracting"}:
                    status = "下载中…"
                else:
                    status = f"云端 · {format_size(size)}" if size else "云端"
            else:
                preview = self.state.preview(pet_id)
                status = "桌面使用中" if self.state.instance_for_pet(pet_id) else ("浏览中" if selected else "")
                if any(self._updates[pet_id]):
                    status = f"{status} · 有新版" if status else "有新版"
            card = PetChoiceButton(item, preview, self.theme, selected,
                                   lambda key=pet_id: self.hub.browse(key, keep_scroll=not cloud), status=status)
            self._cards[pet_id] = card
            if cloud:
                self._cloud_entries[pet_id] = item
                card.setObjectName(f"cloudPet_{pet_id}")
            grid.addWidget(card, i // 4, i % 4)
        for column_index in range(4):
            grid.setColumnStretch(column_index, 1)
        self.body.addLayout(grid)


class ActionsPage(HubPage):
    _FORM_LABEL_ROLE = Qt.ItemDataRole.UserRole + 1

    def __init__(self, hub):
        super().__init__(hub, "动作与罗盘")
        s = self.state
        if s.instance is None:
            self.compass = None
            self.body.addWidget(label("召唤到桌面后可用", "caption"))
            pet = s.snapshot.by_id(hub.browsing_pet_id)
            if pet is not None:
                for action in pet.actions:
                    if action.show_in_menu:
                        self.body.addWidget(label(action.label))
            self.body.addStretch()
            self._struct_sig = self._compute_struct_sig()
            return
        self.head.addWidget(self.button("随机动作", s.random_command, name="random", symbol="random"))
        showcase = self.button("动作展示", MenuCommand("showcase"), name="showcase", symbol="showcase")
        showcase.setToolTip(SHOWCASE_DESCRIPTION)
        showcase.setAccessibleDescription(SHOWCASE_DESCRIPTION)
        self.head.addWidget(showcase)
        self._last_clicked_track_id = None
        self._last_clicked_at = 0.0
        if hub.wallpapers is not None and hub.wallpapers.catalog.for_pet(s.pet_id):
            downloads = FlowLayout(spacing=6)
            self.body.addLayout(downloads)
            self.add_wallpaper_buttons(downloads, s.pet_id, "actions")
        if s.has_multiple_forms:
            self._form_controls()
        self._music_index = self.body.count()
        self._music_panel = None
        self._music_sig = None
        self.sync_music_catalog()

        main = row(gap=10)
        self.body.addLayout(main)
        self._details_button = self.button("参数详解", lambda: hub.run(self.state.toggle_command("menu_details_enabled")),
                                           name="actionDetails", role="quiet", checked=s.settings.menu_details_enabled)
        actions, group = self.group("动作目录", accessory=self._details_button)
        main.addWidget(actions, 3)
        if s.has_multiple_forms:
            scope_bar = row(gap=8)
            scope_bar.addWidget(label("筛选范围", "caption"))
            scope_pill = SegmentedPill((("current", "当前形态"), ("all", "全部形态")),
                                       "all" if hub.all_forms else "current",
                                       hub.choose_action_scope, key="action_scope")
            scope_bar.addWidget(scope_pill)
            scope_bar.addStretch()
            group.addLayout(scope_bar)
        forms = tuple(form.key for form in s.forms) if hub.all_forms else (s.form,)
        interactions = tuple(dict.fromkeys(
            action for form in forms for action in s.interactions_for(form)
        ))
        movements = tuple(dict.fromkeys(action for form in forms for action, _ in s.movements_for(form)))
        categories = [("interact", "互动")] if interactions else []
        categories.append(("move", "位移与待机"))
        ids_by_category = {"interact": interactions, "move": movements}
        extras = s.extra_actions
        if extras:
            categories.append(("other", "其他动作"))
            ids_by_category["other"] = extras
        if hub.category not in dict(categories):
            hub.category = categories[0][0]
        group.addWidget(SegmentedPill(categories, hub.category, hub.choose_category, key="category"))
        self.action_list = QListWidget()
        self.action_list.setObjectName("actionList")
        self.action_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        if hub.all_forms:
            self.action_list.setItemDelegate(_ActionFormDelegate(self.theme, self.action_list))
        ids = ids_by_category[hub.category]
        item_height = max(28, self.fontMetrics().height() + 8)
        visible_rows = max(4, min(10, len(ids)))
        self.action_list.setMinimumHeight(item_height * visible_rows + 4)
        self.action_list.setMaximumHeight(item_height * max(visible_rows, min(14, len(ids))) + 4)
        self.action_list.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        for action in ids:
            d = s.catalog.definition(action)
            item = QListWidgetItem(d.label)
            if d.audio_path:
                item.setIcon(icon("sound", self.theme.accent))
            item.setSizeHint(QSize(0, item_height))
            item.setData(Qt.ItemDataRole.UserRole, action)
            if hub.all_forms:
                form = s.catalog.form_for_action(action, s.form)
                owner = s.label_for_form(form) if form else "通用"
                item.setData(self._FORM_LABEL_ROLE, owner)
                item.setData(Qt.ItemDataRole.AccessibleTextRole, f"{d.label} · {owner}")
                item.setToolTip(f"{d.label} · {owner}")
            self.action_list.addItem(item)
        group.addWidget(self.action_list, 1)
        self.detail = label("", "caption", wrap=True)
        self.detail.setObjectName("actionParameters")
        group.addWidget(self.detail)
        self.play = self.button("在桌面播放", self._play, name="playAction", symbol="actions", role="primary")
        group.addWidget(self.play)
        index = list(ids).index(hub.selected_action) if hub.selected_action in ids else 0
        self.action_list.currentRowChanged.connect(self._select)
        self.action_list.setCurrentRow(index)
        self.action_list.itemActivated.connect(lambda _item: self._play())

        self.compass = None
        if s.any_gaze:
            panel, control = self.group("注视罗盘")
            main.addWidget(panel, 2)
            if s.gaze_here:
                angles = s.catalog.look_degrees_for(s.form)
                control.addWidget(label(f"{len(angles)} 向 · 每格 {360/len(angles):g}°", "caption"))
                self.compass = GazeCompassWidget(angles, self.theme, s.preview(s.pet_id))
                self.compass.directionChosen.connect(lambda v: hub.run(MenuCommand("look", v)))
                control.addWidget(self.compass, 1)
                self.direction_label = label("", "accent")
                self.direction_label.setAlignment(CENTER)
                control.addWidget(self.direction_label)
                self.free = self.button("恢复自由注视", MenuCommand("free_look"), name="freeLook", symbol="restore")
                control.addWidget(self.free)
                self.sync_direction()
            else:
                control.addWidget(label(f"{s.form_label}期间暂停注视。恢复常态后可使用罗盘。", "caption", wrap=True))
                control.addStretch()
        self.body.addStretch()
        self._struct_sig = self._compute_struct_sig()

    def _compute_struct_sig(self):
        s = self.state
        return (
            self.hub.theme,
            s.instance_id,
            s.pet_id,
            s.form,
            id(s.catalog) if s.instance is not None else None,
            self.hub.all_forms,
            self.hub.category,
        )

    def _compute_music_sig(self):
        s = self.state
        if s.instance is None:
            return None
        return (
            s.has_music,
            s.music_config,
            s.can_import_music,
            s.form_music_mode,
            tuple(s.form_music_tracks),
            getattr(self.hub, "music_category", "all"),
        )

    def sync(self):
        if self._compute_struct_sig() != getattr(self, "_struct_sig", None):
            return False
        if self.state.instance is None:
            return True
        self._details_button.setChecked(self.state.settings.menu_details_enabled)
        self._select(self.action_list.currentRow())
        if self._compute_music_sig() != self._music_sig:
            self.sync_music_catalog()
        else:
            self._sync_playback()
        self.sync_direction()
        return True

    def _form_controls(self):
        s = self.state
        section = surface()
        section.setObjectName("formsSection")
        line = row(section)
        line.setContentsMargins(10, 10, 10, 10)
        line.addWidget(label("形态", "caption"), 0, Qt.AlignmentFlag.AlignTop)
        flow = FlowLayout()
        for form in s.forms:
            flow.addWidget(self.button(form.label, MenuCommand("form", form.key),
                                       name=s.form_control_name(form.key), checked=form.key == s.form,
                                       elide=True))
        line.addLayout(flow, 1)
        self.body.addWidget(section)

    def sync_music_catalog(self):
        # A catalog reply can arrive while the compass is waiting for a rendered pose.
        # Replace only the music section so the active pointer gesture keeps its target.
        if self.state.instance is None:
            return
        self._music_label = None
        self._music_list = None
        self._track_widgets = {}
        self._playback_sig = None
        previous = self._music_panel
        self._music_panel = self._form_music_controls() if self.state.has_music else self._music_pack_download_prompt()
        if previous is not None:
            # Reused download widgets have already moved into the new section.
            for key, widget in tuple(self._progress_widgets.items()):
                if previous.isAncestorOf(widget):
                    del self._progress_widgets[key]
            self.body.removeWidget(previous)
            previous.hide()
            previous.setParent(None)
            previous.deleteLater()
        if self._music_panel is not None:
            self.body.insertWidget(self._music_index, self._music_panel)
        self._music_sig = self._compute_music_sig()
        self._sync_playback()

    def _sync_playback(self):
        if self._music_label is None:
            return
        s = self.state
        track = s.current_music_track
        current = track.id if track else None
        playing, paused = s.music_playing, s.music_paused
        signature = current, playing, paused
        if signature == self._playback_sig:
            return
        previous = self._playback_sig[0] if self._playback_sig else None
        self._playback_sig = signature
        if playing and track is not None:
            artist = f" — {track.artist}" if track.artist else ""
            now_playing = f"正在播放：《{track.title}》{artist}"
        elif paused and track is not None:
            now_playing = f"已暂停：《{track.title}》"
        else:
            now_playing = f"共 {len(s.form_music_tracks)} 首 · 点击点播或随机播放"
        self._music_label.setText(now_playing)
        toggle = "暂停播放" if playing else ("继续播放" if paused and track else "开始播放")
        self._music_toggle.setText(toggle)
        self._music_toggle.setAccessibleName(toggle)
        self._music_toggle.setChecked(playing)
        set_label_role(self._music_toggle, "" if playing else "primary")
        set_label_role(self._music_next, "primary" if playing else "")
        if previous == current:
            return
        old = self._track_widgets.get(previous)
        new = self._track_widgets.get(current)
        if self._music_list is not None:
            scroll = self._music_list.verticalScrollBar()
            position = scroll.value()
            if old is not None:
                old.setIcon(QIcon())
            if new is not None:
                new.setIcon(icon("sound", self.theme.accent))
            self._music_list.setCurrentItem(new)
            scroll.setValue(position)
        else:
            if old is not None:
                old.setChecked(False)
            if new is not None:
                new.setChecked(True)

    def _form_music_controls(self):
        s = self.state
        cfg = s.music_config
        if cfg is None:
            return
        tracks = s.form_music_tracks
        panel, group = self.group(s.form_music_label)
        self._music_label = ElidedLabel("", "caption")
        self._music_label.setObjectName("hubMusicNowPlaying")
        group.addWidget(self._music_label)
        if s.has_form_music:
            mode_row = FlowLayout(spacing=6)
            mode_row.addWidget(self.button(
                "动作原声",
                MenuCommand("form_music_mode", "action_audio"),
                name="hubFormMusicActionAudio",
                checked=s.form_music_mode == "action_audio",
                role="primary" if s.form_music_mode == "action_audio" else "",
            ))
            mode_row.addWidget(self.button(
                "曲库伴奏（播完一曲再退形态）",
                MenuCommand("form_music_mode", "music_library"),
                name="hubFormMusicLibrary",
                checked=s.form_music_mode == "music_library",
                role="primary" if s.form_music_mode == "music_library" else "",
            ))
            group.addLayout(mode_row)
        controls = FlowLayout(spacing=6)
        self._music_toggle = self.button("开始播放", MenuCommand("music_toggle"), name="hubMusicToggle",
                                         checked=False, role="primary")
        self._music_next = self.button("换一首", MenuCommand("music_next"), name="hubMusicNext", symbol="random")
        controls.addWidget(self._music_toggle)
        controls.addWidget(self._music_next)
        if s.can_import_music:
            controls.addWidget(self.button("导入本地曲目", MenuCommand("music_import"), name="hubMusicImport", symbol="folder"))
        music_ctrl = getattr(self.hub, "music_packs", None)
        if music_ctrl is not None:
            entries = music_ctrl.all_known_entries()
            for entry in entries:
                task = music_ctrl.task_for(entry.pack_id)
                if task.phase in {"downloading", "extracting"}:
                    continue
                if not music_ctrl.is_installed(entry.pack_id) and entry.download_url:
                    size_s = f" · {format_size(entry.size_bytes)}" if entry.size_bytes else ""
                    count_s = f" · {entry.track_count} 首" if entry.track_count else ""
                    btn = self.button(
                        "下载音乐包",
                        lambda p=entry.pack_id: music_ctrl.start_download(p),
                        name=f"actionsMusicPackDownload_{entry.pack_id}",
                        symbol="download",
                        role="primary" if not tracks else "",
                    )
                    btn.setToolTip(f"{entry.display_name}{count_s}{size_s}\n{entry.description or '点击下载官方原声曲库'}")
                    controls.addWidget(btn)
                elif music_ctrl.has_update(entry) and entry.download_url:
                    size_s = f" · {format_size(entry.size_bytes)}" if entry.size_bytes else ""
                    btn = self.button(
                        "更新音乐包",
                        lambda p=entry.pack_id: music_ctrl.start_download(p),
                        name=f"actionsMusicPackUpdate_{entry.pack_id}",
                        symbol="download",
                    )
                    btn.setToolTip(f"更新「{entry.display_name}」{size_s}")
                    controls.addWidget(btn)
        group.addLayout(controls)
        if music_ctrl is not None:
            for entry in entries:
                task = music_ctrl.task_for(entry.pack_id)
                if task.phase in {"downloading", "extracting"}:
                    dl_row = row(gap=6)
                    self.track_progress(music_ctrl, entry.pack_id, "modular", dl_row,
                                        f"actionsMusicPackProgress_{entry.pack_id}")
                    if task.phase == "downloading":
                        dl_row.addWidget(self.button(
                            "取消",
                            lambda p=entry.pack_id: music_ctrl.cancel_download(p),
                            name=f"actionsMusicPackCancel_{entry.pack_id}",
                            role="quiet",
                        ))
                    group.addLayout(dl_row)
                elif task.phase == "error" and task.message:
                    group.addWidget(label(task.message, "warning", wrap=True))

        vocal_tracks = tuple(t for t in tracks if not t.is_custom and t.category == "vocal")
        ost_tracks = tuple(t for t in tracks if not t.is_custom and t.category != "vocal")
        custom_tracks = tuple(t for t in tracks if t.is_custom)
        cat_options = [("all", f"全部 ({len(tracks)})")]
        if vocal_tracks:
            cat_options.append(("vocal", f"主题曲 ({len(vocal_tracks)})"))
        if ost_tracks:
            cat_options.append(("ost", f"原声配乐 ({len(ost_tracks)})"))
        if custom_tracks:
            cat_options.append(("custom", f"本地导入 ({len(custom_tracks)})"))

        active_cat = getattr(self.hub, "music_category", "all")
        if active_cat not in dict(cat_options):
            active_cat = "all"
            self.hub.music_category = "all"
        if len(cat_options) > 2:
            group.addWidget(SegmentedPill(
                cat_options, active_cat, self.hub.choose_music_category, key="music_category",
            ))

        if active_cat == "vocal":
            shown = vocal_tracks
        elif active_cat == "ost":
            shown = ost_tracks
        elif active_cat == "custom":
            shown = custom_tracks
        else:
            shown = tracks

        if len(tracks) > 6:
            track_list = QListWidget()
            track_list.setObjectName("musicTrackList")
            track_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            item_height = max(27, self.fontMetrics().height() + 7)
            track_list.setFixedHeight(item_height * max(1, min(6, len(shown))) + 2)
            self._music_list = track_list
            for item in shown:
                artist_part = f" · {item.artist}" if item.artist else ""
                if item.duration_ms > 0:
                    mins, secs = divmod(item.duration_ms // 1000, 60)
                    dur_part = f"  [{mins:02d}:{secs:02d}]"
                else:
                    dur_part = ""
                badge = " [自导]" if item.is_custom else (" [主题曲]" if item.category == "vocal" else "")
                row_item = QListWidgetItem(f"{item.title}{artist_part}{badge}{dur_part}")
                self._track_widgets[item.id] = row_item
                row_item.setSizeHint(QSize(0, item_height))
                row_item.setData(Qt.ItemDataRole.UserRole, item.id)
                track_list.addItem(row_item)

            def _select_track(li, *, from_activate=False):
                track_id = li.data(Qt.ItemDataRole.UserRole)
                now = monotonic()
                if (
                    track_id == self._last_clicked_track_id
                    and (now - self._last_clicked_at) < 0.4
                ):
                    return
                self._last_clicked_track_id = track_id
                self._last_clicked_at = now
                self.hub.run(MenuCommand("music_select", track_id))

            track_list.itemClicked.connect(lambda li: _select_track(li, from_activate=False))
            track_list.itemActivated.connect(lambda li: _select_track(li, from_activate=True))
            group.addWidget(track_list)
            if custom_tracks:
                custom_flow = FlowLayout(spacing=6)
                for item in custom_tracks:
                    rm = self.button(
                        f"删《{item.title}》", MenuCommand("music_remove", item.id),
                        name=f"musicRemove_{item.id}", role="quiet", elide=True,
                    )
                    rm.setToolTip(f"移除自定义曲目《{item.title}》")
                    custom_flow.addWidget(rm)
                group.addLayout(custom_flow)
        else:
            tracks_flow = FlowLayout(spacing=6)
            for item in shown:
                tag = " [自导]" if item.is_custom else ""
                button = self.button(
                    f"{item.title}{tag}", MenuCommand("music_select", item.id),
                    name=f"musicTrack_{item.id}", checked=False, elide=True,
                )
                self._track_widgets[item.id] = button
                tracks_flow.addWidget(button)
                if item.is_custom:
                    rm = self.button(
                        "删", MenuCommand("music_remove", item.id),
                        name=f"musicRemove_{item.id}", role="quiet",
                    )
                    rm.setToolTip(f"移除自定义曲目《{item.title}》")
                    tracks_flow.addWidget(rm)
            group.addLayout(tracks_flow)
        return panel

    def _music_pack_download_prompt(self):
        music_ctrl = getattr(self.hub, "music_packs", None)
        entries = music_ctrl.all_known_entries() if music_ctrl is not None else ()
        can_import = self.state.can_import_music
        if not entries and not can_import:
            return
        title = "原声音乐 · 按需下载官方原声曲库" if entries else "原声音乐"
        panel, group = self.group(title)
        if entries:
            group.addWidget(label("官方原声曲库已拆分为独立音乐包，下载后可随时点播或供奏乐形态自动伴奏；也可直接导入本地音乐。", "caption", wrap=True))
        controls = FlowLayout(spacing=6)
        for entry in entries:
            task = music_ctrl.task_for(entry.pack_id)
            if task.phase in {"downloading", "extracting"}:
                dl_row = row(gap=6)
                self.track_progress(music_ctrl, entry.pack_id, "modular", dl_row,
                                    f"actionsMusicPackProgress_{entry.pack_id}")
                if task.phase == "downloading":
                    dl_row.addWidget(self.button(
                        "取消",
                        lambda p=entry.pack_id: music_ctrl.cancel_download(p),
                        name=f"actionsMusicPackCancel_{entry.pack_id}",
                        role="quiet",
                    ))
                group.addLayout(dl_row)
                continue
            if entry.download_url:
                size_s = f" · {format_size(entry.size_bytes)}" if entry.size_bytes else ""
                count_s = f" · {entry.track_count} 首" if entry.track_count else ""
                btn = self.button(
                    "下载音乐包",
                    lambda p=entry.pack_id: music_ctrl.start_download(p),
                    name=f"actionsMusicPackDownload_{entry.pack_id}",
                    symbol="download",
                    role="primary",
                )
                btn.setToolTip(f"{entry.display_name}{count_s}{size_s}\n{entry.description or '点击下载官方原声曲库'}")
                controls.addWidget(btn)
            if task.phase == "error" and task.message:
                group.addWidget(label(task.message, "warning", wrap=True))
        if can_import:
            controls.addWidget(self.button("导入本地曲目", MenuCommand("music_import"), name="hubMusicImport", symbol="folder"))
        group.addLayout(controls)
        return panel

    def _select(self, index):
        item = self.action_list.item(index)
        if item is None:
            return
        action = item.data(Qt.ItemDataRole.UserRole)
        self.hub.selected_action = action
        if self.state.settings.menu_details_enabled:
            text = self.state.action_detail(action)
            spec = self.state.catalog.spec(action)
            text += f"。每帧 {min(spec.durations)}–{max(spec.durations)} 毫秒，末帧停留 {spec.hold_ms} 毫秒。"
        else:
            definition = self.state.catalog.definition(action)
            spec = self.state.catalog.spec(action)
            parts = []
            if definition.audio_path:
                parts.append("含专属音效")
            parts.append("循环播放" if spec.loops is None else (
                "单次播放" if spec.loops == 1 else f"播放 {spec.loops} 次"
            ))
            parts.append("双击条目或点击下方按钮可在桌面播放")
            text = " · ".join(parts)
        self.detail.setText(text)

    def _play(self):
        action = self.hub.selected_action
        if action is not None:
            target = None
            catalog = self.state.catalog
            if (
                self.hub.all_forms and catalog.has_form_bursts
                and catalog.definition(action).role is ActionRole.BURST_MOVE
            ):
                target = catalog.form_for_action(action, self.state.form)
            self.hub.run(MenuCommand("action", action, target))

    def sync_direction(self):
        if self.compass:
            value = self.state.instance._fixed_look_degrees
            self.compass.set_direction(value)
            self.direction_label.setText("自由注视" if value is None else f"固定方向　{value:g}°")
            self.free.setEnabled(value is not None)


class _ActionFormDelegate(QStyledItemDelegate):
    """Show the owning form beside the action name in the full directory."""

    def __init__(self, theme, parent):
        super().__init__(parent)
        self.theme = theme

    def paint(self, painter, option, index):
        styled = QStyleOptionViewItem(option)
        self.initStyleOption(styled, index)
        name = styled.text
        styled.text = ""
        widget = styled.widget
        widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, styled, painter, widget)
        area = styled.rect.adjusted(8, 0, -7, 0)
        if not styled.icon.isNull():
            area.adjust(styled.decorationSize.width() + 5, 0, 0, 0)
        font = QFont(styled.font)
        font.setPixelSize(12)
        metrics = QFontMetrics(font)
        owner = index.data(ActionsPage._FORM_LABEL_ROLE)
        owner = metrics.elidedText(owner, Qt.TextElideMode.ElideRight, max(0, area.width() // 2 - 10))
        width, height = metrics.horizontalAdvance(owner) + 10, metrics.height() + 2
        badge = QRect(area.right() - width + 1, area.center().y() - height // 2, width, height)
        selected = styled.state & QStyle.StateFlag.State_Selected
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(self.theme.canvas if selected else self.theme.tint))
        painter.drawRoundedRect(badge, 4, 4)
        painter.setFont(font)
        painter.setPen(QColor(self.theme.accent))
        painter.drawText(badge, CENTER, owner)
        painter.setFont(styled.font)
        painter.setPen(QColor(self.theme.accent if selected else self.theme.text))
        area.setRight(badge.left() - 5)
        name = painter.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, area.width())
        painter.drawText(area, LEFT, name)
        painter.restore()


class BehaviorPage(HubPage):
    def __init__(self, hub):
        super().__init__(hub, "行为与声音")
        s, cfg = self.state, self.state.settings
        self._switches = {}
        self._segments = {}
        self._voice_preview = None
        self._voice_slider = None
        self._voice_pct = None
        self._voice_debounce = None
        self._wander_summary = None
        self._wander_freq_label = None
        self._auto_summary = None
        self.body.addWidget(label("以下行为与声音偏好适用于全部灵伴。", "caption", wrap=True))
        if s.has_voice:
            self._add_voice_settings()
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(9)
        self.body.addLayout(grid)
        wander, w = self.group("漫游与移动")
        reason = s.wander_reason
        self._switches["wander_enabled"], self._wander_summary = self._setting_with_summary(
            w, "自动闲逛", reason or "空闲时在屏幕内走动。", "wander_enabled",
        )
        self._wander_freq_label = label(
            "闲逛频率" if (cfg.wander_enabled and not reason) else "闲逛频率（开启自动闲逛后可调）", "caption",
        )
        w.addWidget(self._wander_freq_label)
        self._segments["wander_intensity"] = self.segments(
            w, "wander_intensity", INTENSITIES, cfg.wander_intensity, enabled=cfg.wander_enabled and not reason,
        )
        w.addWidget(label("移动速度", "caption"))
        self._segments["movement_speed"] = self.segments(w, "movement_speed", SPEEDS, cfg.movement_speed)
        w.addStretch()
        grid.addWidget(wander, 0, 0)
        mind, m = self.group("目光与自主")
        if s.any_gaze:
            gaze = self.setting(m, "鼠标注视", "目光随鼠标移动。" if s.gaze_here else "驻留形态暂停注视。", "gaze_enabled")
            gaze.setEnabled(s.gaze_here)
            self._switches["gaze_enabled"] = gaze
            self._segments["gaze_mode"] = self.segments(
                m, "gaze_mode", (("active", "移动时注视"), ("always", "始终注视")),
                cfg.gaze_mode, enabled=cfg.gaze_enabled and s.gaze_here,
            )
        paused = cfg.wander_enabled or (cfg.gaze_enabled and s.gaze_here and cfg.gaze_mode == "always")
        self._switches["autonomous_actions_enabled"], self._auto_summary = self._setting_with_summary(
            m, "自主小动作", "闲逛或始终注视期间暂停。" if paused else "安静时偶尔做一个小动作。",
            "autonomous_actions_enabled",
        )
        if s.has_multiple_forms or s.catalog.has_transformations:
            self._switches["auto_form_switch_enabled"] = self.setting(
                m, "自动切换形态", "按灵伴设定的驻留时间和规则切换形态。", "auto_form_switch_enabled",
            )
            m.addWidget(label("切换形态方式", "caption"))
            self._segments["form_switch_mode"] = self.segments(
                m, "form_switch_mode", FORM_SWITCH_MODES, cfg.form_switch_mode,
            )
        if s.catalog.has_audio:
            self._switches["sound_enabled"] = self.setting(m, "动作音效", "随动作播放灵伴的原声。", "sound_enabled")
        m.addStretch()
        grid.addWidget(mind, 0, 1)
        for col in (0, 1):
            grid.setColumnStretch(col, 1)
        keys, k = self.group("悬停数字快捷键")
        self.hook_status = label("", "accent")
        self.hook_status.setObjectName("hookStatus")
        self._switches["hover_digits_enabled"] = self.setting(
            k, "启用数字键", "鼠标指向灵伴实体时，按已分配的数字键触发动作。组合键和未分配的数字键交给前台应用。",
            "hover_digits_enabled",
            enabled=s.app._settings.hover_digits_enabled,
            callback=lambda: hub.run(MenuCommand("toggle", not self.state.app._settings.hover_digits_enabled,
                                                 "hover_digits_enabled")),
        )
        k.addWidget(self.hook_status)
        self.sync_hook()
        matrix = QGridLayout()
        matrix.setContentsMargins(0, 0, 0, 0)
        matrix.setSpacing(3)
        mapping = dict(s.digit_shortcut_labels())
        for digit in range(10):
            cap = QFrame()
            cap.setObjectName(f"keycap{digit}")
            cap.setProperty("role", "keycap")
            cap.setAccessibleName(f"{digit}　{mapping.get(digit, '未分配')}")
            inner = column(cap, 3, 0)
            number = label(str(digit), "accent")
            number.setAlignment(CENTER)
            title = label(mapping.get(digit, "未分配"), "caption", wrap=True)
            title.setAlignment(CENTER)
            inner.addWidget(number)
            inner.addWidget(title)
            matrix.addWidget(cap, digit//5, digit%5)
            matrix.setColumnStretch(digit%5, 1)
        k.addLayout(matrix)
        double_click = s.double_click_label()
        double_click_hint = label(
            f"左键双击播放{double_click}。" if double_click else "当前形态没有可双击播放的互动。",
            "caption", wrap=True,
        )
        double_click_hint.setObjectName("doubleClickActionHint")
        k.addWidget(double_click_hint)
        self.body.addWidget(keys)
        self.body.addStretch()
        self._struct_sig = self._compute_struct_sig()

    def _setting_with_summary(self, layout, title, summary, key):
        bar = row()
        words = column(gap=2)
        words.addWidget(label(title))
        summary_label = label(summary, "caption", wrap=True)
        words.addWidget(summary_label)
        bar.addLayout(words, 1)
        enabled = getattr(self.state.settings, key)
        switch = ToggleSwitch(title, enabled, self.theme, lambda: self.hub.run(self.state.toggle_command(key)))
        switch.setObjectName(key)
        switch.setAccessibleDescription(summary)
        bar.addWidget(switch)
        layout.addLayout(bar)
        return switch, summary_label

    def _compute_struct_sig(self):
        s = self.state
        return (
            self.hub.theme,
            s.instance_id,
            s.pet_id,
            s.form,
            id(s.catalog) if s.instance is not None else None,
        )

    def sync(self):
        if self._compute_struct_sig() != self._struct_sig or self.state.instance is None:
            return False
        s, cfg = self.state, self.state.settings
        for key in ("voice_enabled", "voice_on_click_enabled", "voice_subtitles_enabled", "voice_autoplay_enabled",
                    "wander_enabled", "gaze_enabled", "autonomous_actions_enabled",
                    "auto_form_switch_enabled", "sound_enabled"):
            if key in self._switches:
                self._switches[key].setChecked(getattr(cfg, key))
        if "hover_digits_enabled" in self._switches:
            self._switches["hover_digits_enabled"].setChecked(s.app._settings.hover_digits_enabled)
        if self._voice_preview is not None:
            self._voice_preview.setEnabled(cfg.voice_enabled or cfg.voice_subtitles_enabled)
        if self._voice_slider is not None and not self._voice_slider.isSliderDown() and not self._voice_debounce.isActive():
            vol = round(cfg.voice_volume * 100)
            self._last_committed_volume = vol
            with QSignalBlocker(self._voice_slider):
                self._voice_slider.setValue(vol)
            self._voice_pct.setText(f"{vol}%")
        reason = s.wander_reason
        if self._wander_summary is not None:
            self._wander_summary.setText(reason or "空闲时在屏幕内走动。")
        if self._wander_freq_label is not None:
            self._wander_freq_label.setText(
                "闲逛频率" if (cfg.wander_enabled and not reason) else "闲逛频率（开启自动闲逛后可调）"
            )
        if "wander_intensity" in self._segments:
            self._segments["wander_intensity"].set_current(cfg.wander_intensity)
            self._segments["wander_intensity"].setEnabled(cfg.wander_enabled and not reason)
        if "movement_speed" in self._segments:
            self._segments["movement_speed"].set_current(cfg.movement_speed)
        if "gaze_enabled" in self._switches:
            self._switches["gaze_enabled"].setEnabled(s.gaze_here)
        if "gaze_mode" in self._segments:
            self._segments["gaze_mode"].set_current(cfg.gaze_mode)
            self._segments["gaze_mode"].setEnabled(cfg.gaze_enabled and s.gaze_here)
        if self._auto_summary is not None:
            paused = cfg.wander_enabled or (cfg.gaze_enabled and s.gaze_here and cfg.gaze_mode == "always")
            self._auto_summary.setText("闲逛或始终注视期间暂停。" if paused else "安静时偶尔做一个小动作。")
        if "form_switch_mode" in self._segments:
            self._segments["form_switch_mode"].set_current(cfg.form_switch_mode)
        self.sync_hook()
        return True

    def _add_voice_settings(self):
        cfg = self.state.settings
        preview = self.button("试听一句", MenuCommand("speak"), name="voice_preview", role="quiet")
        preview.setEnabled(cfg.voice_enabled or cfg.voice_subtitles_enabled)
        self._voice_preview = preview
        panel, layout = self.group("角色语音", accessory=preview)
        self._switches["voice_enabled"] = self.setting(layout, "播放语音", "", "voice_enabled")
        self._switches["voice_on_click_enabled"] = self.setting(layout, "左键点击说话", "轻点桌面灵伴时说一句话。", "voice_on_click_enabled")
        self._switches["voice_subtitles_enabled"] = self.setting(layout, "语音字幕", "在灵伴上方显示对白。", "voice_subtitles_enabled")
        self._switches["voice_autoplay_enabled"] = self.setting(layout, "互动自动说话", "在合适的互动或形态切换时播放语音。", "voice_autoplay_enabled")

        layout.addSpacing(6)
        controls = row()
        controls.addWidget(label("语音音量"))
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setObjectName("voice_volume")
        slider.setAccessibleName("语音音量")
        slider.setRange(0, 100)
        slider.setTracking(False)
        slider.setValue(round(cfg.voice_volume * 100))
        controls.addWidget(slider, 1)
        percentage = label(f"{slider.value()}%", "caption")
        percentage.setFixedWidth(percentage.fontMetrics().horizontalAdvance("100%") + 6)
        percentage.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        controls.addWidget(percentage)
        self._voice_slider = slider
        self._voice_pct = percentage
        self._voice_debounce = QTimer(self)
        self._voice_debounce.setSingleShot(True)
        self._voice_debounce.setInterval(200)
        self._last_committed_volume = slider.value()
        slider.sliderMoved.connect(lambda value: percentage.setText(f"{value}%"))

        def commit_volume(value=None):
            self._voice_debounce.stop()
            val = slider.sliderPosition() if value is None else value
            percentage.setText(f"{val}%")
            if val == self._last_committed_volume:
                return
            self._last_committed_volume = val
            self.hub.run(MenuCommand("voice_volume", val / 100))

        self._commit_volume = commit_volume
        self._voice_debounce.timeout.connect(lambda: commit_volume(slider.value()))
        slider.sliderReleased.connect(lambda: commit_volume(slider.sliderPosition()))

        def on_volume_changed(value):
            percentage.setText(f"{value}%")
            if not slider.isSliderDown() and value != self._last_committed_volume:
                self._voice_debounce.start()

        slider.valueChanged.connect(on_volume_changed)
        layout.addLayout(controls)
        self.body.addWidget(panel)

    def flush_pending(self):
        if self._voice_slider is not None and self._voice_debounce.isActive():
            self._commit_volume(self._voice_slider.value())

    def sync_hook(self):
        status = self.hub.manager.hook_status()
        if "不可用" in status:
            role = "warning"
        elif "监听中" in status:
            role = "success"
        elif "面板输入中" in status:
            role = "info"
        else:
            role = "caption"
        set_label_role(self.hook_status, role)
        self.hook_status.setText(status)


class DisplayPage(HubPage):
    def __init__(self, hub):
        super().__init__(hub, "显示与系统")
        s, cfg = self.state, self.state.settings
        self._switches = {}
        self._segments = {}
        self._scale_control = None
        self._wallpaper_owners = None
        pair = row(gap=9)
        if s.instance is None:
            self.body.addWidget(label("灵伴尺寸与窗口设置 · 召唤到桌面后可用", "caption"))
        else:
            self._add_instance_controls(pair)
        self.body.addLayout(pair)
        system, settings = self.group("系统与界面")
        settings.addWidget(label("界面主题", "caption"))
        self._segments["ui_theme"] = self.segments(settings, "ui_theme", THEME_OPTIONS, cfg.ui_theme)
        startup = hub.manager.startup_enabled()
        self._switches["startup_enabled"] = self.setting(
            settings, "开机启动", "登录 Windows 后唤醒灵伴。", "startup_enabled", enabled=startup,
            callback=lambda: hub.run(MenuCommand("toggle", not hub.manager.startup_enabled(), "startup_enabled")),
        )
        self._switches["menu_details_enabled"] = self.setting(
            settings, "参数详解", "默认展开动作与浮窗说明。", "menu_details_enabled",
        )
        settings.addStretch()
        pair.addWidget(system, 1)

        self._add_wallpaper_settings()
        self._add_resource_monitor_card()
        self._add_storage_card()
        self.body.addStretch()
        self._struct_sig = self._compute_struct_sig()

    def _compute_struct_sig(self):
        s, cfg = self.state, self.state.settings
        return (
            self.hub.theme,
            s.instance_id,
            s.pet_id,
            s.form,
            id(s.catalog) if s.instance is not None else None,
            tuple((p.instance_id, p.pet_id) for p in s.app.instances.values()),
            tuple(sorted(cfg.wallpaper_bindings.items())),
            bool(getattr(s.app, "is_custom_storage", False)),
            getattr(s.app, "storage_fallback_reason", ""),
            str(s.app.active_storage_root()),
        )

    def sync(self):
        if self._compute_struct_sig() != self._struct_sig:
            return False
        s, cfg = self.state, self.state.settings
        if self._scale_control is not None:
            self._scale_control.sync_value(cfg.scale_percent)
        for key, value in (
            ("animation_speed", cfg.animation_speed),
            ("effects_quality", cfg.effects_quality),
            ("ui_theme", cfg.ui_theme),
            ("video_decode_mode", cfg.video_decode_mode),
        ):
            if key in self._segments:
                self._segments[key].set_current(value)
        for key in ("always_on_top", "menu_details_enabled", "wallpaper_sync_enabled", "wallpaper_restore_on_exit"):
            if key in self._switches:
                self._switches[key].setChecked(getattr(cfg, key))
        if "startup_enabled" in self._switches:
            self._switches["startup_enabled"].setChecked(self.hub.manager.startup_enabled())
        if self._wallpaper_owners is not None:
            owner = cfg.wallpaper_owner_instance_id
            idx = self._wallpaper_owners.findData(owner)
            if idx < 0:
                return False
            with QSignalBlocker(self._wallpaper_owners):
                self._wallpaper_owners.setCurrentIndex(idx)
            self._wallpaper_owners.setToolTip(_plain_tooltip(self._wallpaper_owners.currentText()))
        if hasattr(self, "wallpaper_message"):
            self._sync_wallpaper_message()
        self._sync_resource_hud_toggle()
        self.sync_storage()
        return True

    def _add_instance_controls(self, pair):
        s, cfg = self.state, self.state.settings
        scales, layout = self.group("灵伴尺寸")
        self._scale_control = ScaleControl(
            cfg.scale_percent,
            s.scale_label,
            lambda n: self.hub.manager.run(MenuCommand("scale", n), instance_id=s.instance_id),
            on_preview=s.instance.preview_scale,
            on_cancel=s.instance.clear_scale_preview,
            instance=s.instance,
            presets=SCALES,
            minimum=SCALE_MIN,
            maximum=SCALE_MAX,
        )
        layout.addWidget(self._scale_control)
        dimensions = row()
        dimensions.addWidget(ElidedLabel(f"{s.catalog.display_name} · {s.form_label}", "caption"), 1)
        dimensions.addWidget(label("支持 50%–300% 滑动或输入数字", "caption"))
        layout.addLayout(dimensions)
        layout.addWidget(label("灵伴尺寸仅影响当前桌面实例。", "caption"))
        self.body.addWidget(scales)
        display, d = self.group("动画与窗口")
        d.addWidget(label("动画速度", "caption"))
        self._segments["animation_speed"] = self.segments(d, "animation_speed", SPEEDS, cfg.animation_speed)
        if s.catalog.has_optional_effects:
            d.addWidget(label("特效质量", "caption"))
            self._segments["effects_quality"] = self.segments(
                d, "effects_quality", (("full", "完整"), ("simplified", "精简")), cfg.effects_quality,
            )
        self._switches["always_on_top"] = self.setting(
            d, "始终置顶", "仅影响当前桌面实例，使其显示在其他普通窗口上方。", "always_on_top",
        )
        center = self.button("回到屏幕中央", MenuCommand("center"), name="center", symbol="center")
        center.setToolTip("仅移动当前桌面实例。")
        center.setAccessibleDescription(center.toolTip())
        d.addWidget(center)
        d.addStretch()
        pair.addWidget(display, 1)

    def _add_wallpaper_settings(self):
        app = self.state.app
        if not hasattr(app, "wallpaper_sync"):
            return
        settings = self.state.settings
        card, layout = self.group("桌面壁纸")
        for key, title, detail in (
            ("wallpaper_sync_enabled", "随灵伴/形态联动桌面壁纸（默认关闭）", "联动时备份原图，并让 Wallpaper Engine 暂停显示。关闭联动时恢复原图和播放。"),
            ("wallpaper_restore_on_exit", "退出时恢复原壁纸", ""),
        ):
            enabled = getattr(settings, key)
            self._switches[key] = self.setting(
                layout, title, detail, key, enabled=enabled,
                callback=lambda k=key: self.hub.run(MenuCommand(k, not getattr(self.state.settings, k))),
            )
        owners = QComboBox()
        owners.setObjectName("wallpaperOwnerCombo")
        owners.setAccessibleName("跟随的灵伴实例")
        self._wallpaper_owners = owners
        owners.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        owners.setMinimumContentsLength(8)
        owners.addItem("跟随主灵伴", "")
        for instance_id, instance in app.instances.items():
            owners.addItem(f"{instance.catalog.display_name} · {instance_id}", instance_id)
        owner = settings.wallpaper_owner_instance_id
        if owner and owners.findData(owner) < 0:
            owners.addItem(f"已收回 · {owner}", owner)
        owners.setCurrentIndex(owners.findData(owner))
        for index in range(owners.count()):
            owners.setItemData(index, _plain_tooltip(owners.itemText(index)), Qt.ItemDataRole.ToolTipRole)
        owners.setToolTip(_plain_tooltip(owners.currentText()))
        owners.currentTextChanged.connect(lambda text: owners.setToolTip(_plain_tooltip(text)))
        owners.activated.connect(lambda i: self.hub.run(MenuCommand("wallpaper_owner_instance_id", owners.itemData(i))))
        layout.addWidget(label("联动对象", "caption"))
        owner_bar = row(gap=8)
        owner_bar.addWidget(owners, 1)
        owner_bar.addWidget(self.button("立即恢复原壁纸", MenuCommand("restore_wallpaper"), name="restoreWallpaper"))
        layout.addLayout(owner_bar)
        bindings = (
            ("pet", self.state.catalog.display_name, self.state.pet_id),
            ("form", self.state.form_label, f"{self.state.pet_id}:{self.state.form}"),
        ) if self.state.instance is not None else ()
        for scope, name, key in bindings:
            binding = settings.wallpaper_bindings.get(key)
            controls = row(gap=6)
            bind = self.button(f"绑定本地图片 · {name}", MenuCommand("wallpaper_binding", scope),
                               name=f"bindWallpaper_{scope}", elide=True)
            bind.setToolTip(bind.text())
            controls.addWidget(bind)
            if binding:
                controls.addWidget(self.button("清除绑定", MenuCommand("wallpaper_binding", scope, "clear")))
                layout.addWidget(ElidedLabel(binding, "caption"))
            controls.addStretch()
            layout.addLayout(controls)
        self.wallpaper_message = label("", "caption", wrap=True)
        layout.addWidget(self.wallpaper_message)
        app.wallpaper_sync.stateChanged.connect(self._sync_wallpaper_message)
        self._sync_wallpaper_message()
        self.body.addWidget(card)

    def _sync_wallpaper_message(self):
        message = self.state.app.wallpaper_sync.message
        self.wallpaper_message.setText(message)
        self.wallpaper_message.setVisible(bool(message))

    def _add_resource_monitor_card(self):
        self._resource_sampler = self.hub.manager.shared_resource_sampler()
        self._resource_hud_btn = self.button(
            "桌面悬浮监控",
            self.hub.manager.toggle_resource_hud,
            name="toggleResourceHud",
            checked=self.hub.manager.resource_hud_visible,
        )
        self._resource_hud_btn.setToolTip("在桌面显示可拖拽的实时 CPU / 内存 / 显存监控浮窗")
        card, layout = self.group("实时资源占用", accessory=self._resource_hud_btn)
        card.setObjectName("resourceMonitorCard")
        summary_grid = QGridLayout()
        summary_grid.setContentsMargins(0, 2, 0, 2)
        summary_grid.setHorizontalSpacing(14)
        summary_grid.setVerticalSpacing(4)

        def metric_box(target_grid, r, c, title_text, obj_name):
            box = QWidget()
            v = column(box, 0, 2)
            v.addWidget(label(title_text, "caption"))
            val = label("—", "metric")
            val.setObjectName(obj_name)
            v.addWidget(val)
            target_grid.addWidget(box, r, c)
            return val

        self._res_cpu = metric_box(summary_grid, 0, 0, "CPU 占用", "displayResCpu")
        self._res_ram = metric_box(summary_grid, 0, 1, "进程内存 (RAM)", "displayResRam")
        self._res_vram = metric_box(summary_grid, 0, 2, "独显显存 (VRAM)", "displayResVram")
        for col_idx in range(3):
            summary_grid.setColumnStretch(col_idx, 1)
        layout.addLayout(summary_grid)

        self._resource_details_expanded = False
        details_head = row(gap=6)
        self._resource_details_toggle = self.button(
            "展开性能与解码详情",
            self._toggle_resource_details,
            name="displayResourceDetailsToggle",
            role="quiet",
        )
        details_head.addWidget(self._resource_details_toggle)
        details_head.addStretch()
        layout.addLayout(details_head)

        self._resource_details_box = QWidget()
        self._resource_details_box.setObjectName("displayResourceDetailsBox")
        details_layout = column(self._resource_details_box, 0, 6)
        cache_row = row(gap=8)
        cache_row.addWidget(label("帧缓存 / 上限", "caption"))
        self._res_cache = label("—", "caption")
        self._res_cache.setObjectName("displayResCache")
        cache_row.addWidget(self._res_cache)
        cache_row.addStretch()
        details_layout.addLayout(cache_row)
        self._res_detail = label("", "caption", wrap=True)
        self._res_detail.setObjectName("displayResDetail")
        details_layout.addWidget(self._res_detail)
        self._res_video = label("", "caption", wrap=True)
        self._res_video.setObjectName("displayResVideo")
        details_layout.addWidget(self._res_video)
        details_layout.addWidget(label("视频解码引擎", "caption"))
        self._segments["video_decode_mode"] = self.segments(
            details_layout, "video_decode_mode", VIDEO_DECODE_OPTIONS, self.state.settings.video_decode_mode,
        )
        self._resource_details_box.hide()
        layout.addWidget(self._resource_details_box)
        self.body.addWidget(card)

        self._resource_timer = self.hub.manager._resource_timer

    def _toggle_resource_details(self):
        self._resource_details_expanded = not self._resource_details_expanded
        self._resource_details_box.setVisible(self._resource_details_expanded)
        self._resource_details_toggle.setText(
            "收起性能与解码详情" if self._resource_details_expanded else "展开性能与解码详情"
        )

    def _sync_resource_hud_toggle(self):
        btn = getattr(self, "_resource_hud_btn", None)
        if btn is not None:
            btn.setChecked(self.hub.manager.resource_hud_visible)

    def _refresh_resource_monitor(self, snap=None):
        if snap is None:
            snap = self.hub.manager.resource_snapshot()
        self._res_cpu.setText(f"{snap.cpu_percent:.1f}%")
        self._res_vram.setText(format_memory_bytes(snap.vram_dedicated_bytes))
        self._res_ram.setText(format_memory_bytes(snap.ram_working_set_bytes))
        used = format_memory_bytes(snap.surface_cache_bytes)
        cap = format_memory_bytes(snap.surface_cache_budget_bytes) if snap.surface_cache_budget_bytes else "—"
        self._res_cache.setText(f"{used} / {cap}")
        backend = format_backend_label(snap)
        shared = format_memory_bytes(snap.vram_shared_bytes)
        priv = format_memory_bytes(snap.ram_private_bytes)
        resident = format_memory_bytes(snap.resident_cache_bytes)
        self._res_detail.setText(
            f"渲染模式：{backend} · 共享显存 {shared} · 私有内存 {priv} · 常驻待机缓存 {resident} · 活跃灵伴 {snap.pet_count} 只"
        )
        status = "正在硬解视频" if snap.video_hw_active else "当前使用 WebP" if snap.pet_count else "待机"
        self._res_video.setText(f"{snap.hw_summary} · {status}")
        self._sync_resource_hud_toggle()

    def showEvent(self, event):
        super().showEvent(event)
        self.hub.manager.watch_resources(self._refresh_resource_monitor)

    def hideEvent(self, event):
        self.hub.manager.unwatch_resources(self._refresh_resource_monitor)
        super().hideEvent(event)

    def _add_storage_card(self):
        app = self.state.app
        migration = getattr(app, "storage_migration", None)
        mig_state = migration.state if migration is not None else None
        busy = self._storage_busy()
        fallback_reason = getattr(app, "storage_fallback_reason", "")
        is_custom = bool(getattr(app, "is_custom_storage", False))
        badge_text = "盘符离线 · 已回退" if fallback_reason else ("自定义路径" if is_custom else "默认路径")
        badge = label(badge_text, "tag")
        badge.setObjectName("storageModeBadge")
        card, layout = self.group("灵伴资源存储", accessory=badge)
        self.storage_card = card
        card.setObjectName("storageCard")

        active_root = app.active_storage_root()
        path_lbl = ElidedLabel(f"当前目录：{active_root}", "")
        path_lbl.setObjectName("storagePathLabel")
        layout.addWidget(path_lbl)

        self.storage_usage_label = label("", "caption", wrap=True)
        self.storage_usage_label.setObjectName("storageUsageLabel")
        layout.addWidget(self.storage_usage_label)
        app.storage_usage_cache.changed.connect(self._sync_storage_usage)
        self._sync_storage_usage()
        app.storage_usage_cache.request()

        if fallback_reason:
            warn = label(fallback_reason, "warning", wrap=True)
            warn.setObjectName("storageFallbackNotice")
            layout.addWidget(warn)

        self.storage_progress_label = label("", "accent", wrap=True)
        self.storage_progress_label.setObjectName("storageMigrationStatus")
        self.storage_progress_bar = QProgressBar()
        self.storage_progress_bar.setObjectName("storageMigrationProgress")
        self.storage_progress_bar.setTextVisible(False)
        self.storage_progress_bar.setFixedHeight(6)
        layout.addWidget(self.storage_progress_label)
        layout.addWidget(self.storage_progress_bar)
        self._sync_storage_progress(mig_state)

        actions = row(gap=6)
        self.storage_change_btn = self.button(
            "更改存储路径",
            MenuCommand("change_storage_directory"),
            name="changeStorageDir",
            symbol="folder",
        )
        self.storage_change_btn.setEnabled(not busy)
        open_btn = self.button(
            "打开目录",
            MenuCommand("open_storage_directory"),
            name="openStorageDir",
            symbol="folder",
            role="quiet",
        )
        self.storage_reset_btn = self.button(
            "恢复默认",
            MenuCommand("reset_storage_directory"),
            name="resetStorageDir",
            role="quiet",
        )
        self.storage_reset_btn.setEnabled(is_custom and not busy)
        actions.addWidget(self.storage_change_btn)
        actions.addWidget(open_btn)
        actions.addWidget(self.storage_reset_btn)
        actions.addStretch()
        layout.addLayout(actions)
        self.body.addWidget(card)

    def _sync_storage_usage(self):
        measurement = self.state.app.storage_usage_cache.measurement
        if measurement is None:
            self.storage_usage_label.setText("正在统计资源占用…")
            return
        usage = measurement.usage
        if usage is None:
            self.storage_usage_label.setText("无法读取资源占用。")
            return
        if usage.incomplete:
            usage_text = f"当前总占用：{format_usage_total(usage, self.state.app.storage_usage_cache.last_complete_usage)}"
        elif usage.total_bytes > 0:
            parts = []
            if usage.standard_bytes > 0:
                parts.append(f"轻享 {format_storage_size(usage.standard_bytes)}")
            if usage.hd_bytes > 0:
                parts.append(f"原画 {format_storage_size(usage.hd_bytes)}")
            if usage.uhd_bytes > 0:
                parts.append(f"母带 {format_storage_size(usage.uhd_bytes)}")
            if usage.addon_bytes > 0:
                parts.append(f"横幅大招 {format_storage_size(usage.addon_bytes)}")
            if usage.music_bytes > 0:
                parts.append(f"官方音乐 {format_storage_size(usage.music_bytes)}")
            if usage.wallpaper_bytes > 0:
                parts.append(f"壁纸缓存 {format_storage_size(usage.wallpaper_bytes)}")
            breakdown = f"（共 {usage.pack_count} 个资源包 · {' · '.join(parts)}）" if parts else ""
            usage_text = f"当前总占用：{format_storage_size(usage.total_bytes)}{breakdown}"
        else:
            usage_text = "当前总占用：0 B（尚未下载云端资源包，个人配置仍保存在默认目录）"
        self.storage_usage_label.setText(usage_text)

    def _sync_storage_progress(self, mig_state):
        active = mig_state is not None and mig_state.phase in {"copying", "switching", "cleaning"}
        self.storage_progress_label.setVisible(active)
        self.storage_progress_bar.setVisible(active)
        if not active:
            return
        self.storage_progress_label.setText(mig_state.message)
        if mig_state.bytes_total > 0 and mig_state.phase == "copying":
            self.storage_progress_bar.setRange(0, 1000)
            pct = min(1000, round(mig_state.bytes_copied * 1000 / mig_state.bytes_total))
            self.storage_progress_bar.setValue(pct)
        else:
            self.storage_progress_bar.setRange(0, 0)

    def _storage_busy(self):
        app = self.state.app
        return any(getattr(getattr(app, name, None), "is_busy", False)
                   for name in ("storage_migration", "pet_store", "hd_packs", "addon_packs", "music_packs"))

    def sync_storage(self):
        migration = getattr(self.state.app, "storage_migration", None)
        self._sync_storage_progress(migration.state if migration else None)
        busy = self._storage_busy()
        self.storage_change_btn.setEnabled(not busy)
        self.storage_reset_btn.setEnabled(bool(getattr(self.state.app, "is_custom_storage", False)) and not busy)
