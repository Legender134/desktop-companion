"""The companion gallery and control-room pages."""

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QListWidget, QListWidgetItem, QProgressBar, QSlider, QStyle,
    QStyledItemDelegate, QStyleOptionViewItem, QWidget,
)

from ..menu_controller import MenuCommand
from ..models import ActionRole
from ..product import PRODUCT_NAME, PRODUCT_VERSION
from ..resource_locator import resource_path
from ..update_service import format_size
from ..wallpaper_service import wallpaper_for_pet
from .gaze_compass import GazeCompassWidget
from .icons import icon
from .state import FORM_SWITCH_MODES, INTENSITIES, SCALES, SPEEDS, capabilities
from .theme import THEME_OPTIONS
from .widgets import (
    CENTER, LEFT, FigurePlate, FlowLayout, PetChoiceButton, SegmentedPill, SpiritPillButton,
    ToggleSwitch, column, label, row, surface,
)


class HubPage(QWidget):
    def __init__(self, hub, title):
        super().__init__()
        self.hub, self.state, self.theme = hub, hub.manager.state, hub.theme
        self.setObjectName("page")
        self.body = column(self, 21, 13)
        self.head = row(gap=6)
        self.head.addWidget(label(title, "title"), 1)
        self.body.addLayout(self.head)

    def button(self, text, command, *, name="", symbol="", role="", checked=None, elide=False):
        callback = command if callable(command) else lambda: self.hub.manager.run(command)
        b = SpiritPillButton(text, callback, name=name, role=role, checked=checked,
                             symbol=symbol, theme=self.theme, elide=elide)
        b.setAccessibleName(text)
        return b

    def group(self, title, *, gap=6, accessory=None):
        frame = surface()
        layout = column(frame, 11, gap)
        heading = row()
        heading.addWidget(label(title, "heading"), 1)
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
            callback = lambda: self.hub.manager.run(self.state.toggle_command(key))
        switch = ToggleSwitch(title, enabled, self.theme, callback)
        switch.setObjectName(key)
        switch.setAccessibleDescription(summary)
        bar.addWidget(switch)
        layout.addLayout(bar)
        return switch

    def segments(self, layout, key, options, current, *, enabled=True):
        widget = SegmentedPill(options, current, lambda v: self.hub.manager.run(MenuCommand(key, v)), key=key)
        widget.setEnabled(enabled)
        layout.addWidget(widget)
        return widget


class GalleryPage(HubPage):
    def __init__(self, hub):
        super().__init__(hub, "灵伴馆")
        s = self.state
        self.store = hub.pet_store
        self.store_heading = None
        self.head.addWidget(self.button("刷新" if self.store is not None else "重新扫描", self._refresh,
                                        name="rescan", symbol="restore", role="quiet"))
        self.head.addWidget(self.button("打开宠物目录", MenuCommand("open_pets_directory"), symbol="folder", role="quiet"))

        missing = getattr(s.app, "_migrated_missing_pet_id", None)
        if self.store is not None and missing:
            self._add_migration_banner(missing)

        pet = s.snapshot.by_id(hub.browsing)
        entry = self.store.entry_for(hub.browsing) if self.store is not None and pet is None else None
        if entry is not None:
            self._add_cloud_exhibit(entry)
        else:
            pet = pet or s.snapshot.by_id(s.pet_id) or s.snapshot.pets[0]
            hub.browsing = pet.pet_id
            self._add_local_exhibit(pet)

        local_ids = {item.pet_id for item in s.snapshot.pets}
        collection = row()
        collection.addWidget(label("已收录的灵伴", "heading"), 1)
        collection.addWidget(label(f"{len(local_ids)} 只", "caption"))
        self.body.addLayout(collection)
        self._add_pet_grid(s.snapshot.pets)
        if s.snapshot.issues:
            diagnostic = self.button(f"{len(s.snapshot.issues)} 个无效宠物包　{'收起' if hub.show_issues else '查看原因'}",
                                     hub.toggle_issues, name="issues", symbol="info")
            diagnostic.setStyleSheet(f"color: {self.theme.warning}; text-align: left")
            self.body.addWidget(diagnostic)
            if hub.show_issues:
                for issue in s.snapshot.issues:
                    self.body.addWidget(label(f"{issue.pet_directory.name} · {issue.message}", "warning", wrap=True))
        if self.store is not None:
            self._add_store_section(tuple(item for item in self.store.catalog if item.pet_id not in local_ids))
        self.body.addStretch()

    def _refresh(self):
        self.hub.manager.run(MenuCommand("refresh_pets"))
        if self.store is not None:
            self.store.refresh_catalog()
        if self.hub.hd_packs is not None:
            self.hub.hd_packs.refresh_catalog()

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

    def _exhibit(self, pet, preview, theme, subtitle, tags):
        exhibit = surface()
        exhibit.setObjectName("exhibit")
        exhibit.setMinimumHeight(244)
        plate = row(exhibit, 15)
        plate.setContentsMargins(11, 11, 15, 11)
        plate.addWidget(FigurePlate(preview, pet.display_name, theme), 2)
        bio = column(gap=7)
        content = column(gap=7)
        bio.addStretch()
        bio.addLayout(content)
        bio.addStretch()
        content.addWidget(label(subtitle, "accent", wrap=True))
        content.addWidget(label(pet.display_name, "name", wrap=True))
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
        hd_update = (store is not None and store.has_update(pet.pet_id, "hd")) or (
            hd_packs is not None and hd_packs.has_update(pet.pet_id)
        )
        std_update = not pet.is_bundled and store is not None and store.has_update(pet.pet_id, "standard")
        return hd_update, std_update

    def _add_local_exhibit(self, pet):
        s = self.state
        pet_id = pet.pet_id
        store = self.store
        hd_packs = self.hub.hd_packs
        entry = store.entry_for(pet_id) if store is not None else None
        variants = entry.variants if entry is not None else {}
        standard = (
            pet.is_bundled or not pet.is_hd_pack
            or (store is not None and store.is_standard_installed(pet_id))
        )
        store_hd = store is not None and store.is_hd_installed(pet_id)
        installed_hd = pet.is_hd_pack or store_hd or (hd_packs is not None and hd_packs.is_installed(pet_id))
        hd_update, std_update = self._pack_updates(pet)
        tags = capabilities(pet)
        if installed_hd and not standard:
            tags += ("高清 24fps",)
        if hd_update or std_update:
            tags += ("有新版可更新",)
        bio = self._exhibit(pet, s.preview(pet_id), s.theme(pet_id), "浏览中", tags)
        actions = FlowLayout(spacing=8)
        bio.addLayout(actions)

        active = s.pet_id == pet_id
        use = self.button("当前陪伴中" if active else "使用这只灵伴", MenuCommand("pet", pet.pet_id),
                          name="usePet", role="" if active else "primary",
                          symbol="check" if active else "actions")
        use.setEnabled(not active)
        actions.addWidget(use)

        store_task = store.tasks.get(pet_id) if store is not None else None
        hd_task = hd_packs.task_for(pet_id) if hd_packs is not None else None
        if self._add_download_progress(bio, store_task, store, pet_id, "galleryHd"):
            return
        if self._add_download_progress(bio, hd_task, hd_packs, pet_id, "galleryHd"):
            return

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
            size = format_size(variants["standard"].size_bytes)
            suffix = f"（{size}）" if size else ""
            actions.addWidget(self.button(
                f"更新标准版{suffix}", lambda: store.download_variant(pet_id, "standard"),
                name=f"galleryStandardUpdate_{pet_id}", role="" if hd_update else "primary",
                symbol="download",
            ))

        if installed_hd and standard:
            command = MenuCommand("store_remove_variant", "hd", pet_id) if store_hd else MenuCommand(
                "hd_pack_remove", target=pet_id,
            )
            remove = self.button("删除高清包", command, name=f"galleryHdRemove_{pet_id}", role="quiet")
            if store_hd:
                size = store.installed_size_bytes(pet_id, "hd")
                if size:
                    remove.setToolTip(f"已占用 {format_size(size)}")
                    remove.setAccessibleDescription(remove.toolTip())
            actions.addWidget(remove)
            self._add_hd_mode(bio, pet_id, pet.is_hd_pack)
        elif installed_hd and "standard" in variants:
            actions.addWidget(self._store_download_button(pet_id, "standard", variants["standard"], "补充标准版"))

        if store is not None and not pet.is_bundled:
            actions.addWidget(self.button("卸载灵伴", MenuCommand("store_remove_pet", target=pet_id),
                                          name=f"galleryUninstallPet_{pet_id}", role="quiet"))
        self._add_wallpaper_button(actions, pet_id)
        self._add_download_error(bio, store_task)
        self._add_download_error(bio, hd_task)

    def _add_hd_mode(self, bio, pet_id, using_hd):
        switch_row = row(gap=6)
        switch_row.addWidget(label("资源画质", "caption"))
        switch_row.addWidget(SegmentedPill(
            (("default", "标准版"), ("hd", "高清 24fps")),
            "hd" if using_hd else "default",
            lambda mode: self.hub.manager.run(MenuCommand("hd_pack_mode", mode == "hd", pet_id)),
            key=f"gallery_hd_mode_{pet_id}",
        ), 1)
        bio.addLayout(switch_row)

    def _add_hd_action(self, actions, pet_id, variant, download, *, update=False):
        size = f"（{format_size(variant.size_bytes)}）" if variant.size_bytes else ""
        title = "更新" if update else "下载"
        action = "Update" if update else "Download"
        actions.addWidget(self.button(f"{title}高清 {variant.fps}fps 版{size}", download,
                                      name=f"galleryHd{action}_{pet_id}", symbol="download",
                                      role="primary" if update else ""))

    def _add_cloud_exhibit(self, entry):
        pet_id = entry.pet_id
        store = self.store
        preview = store.preview_for(pet_id)
        bio = self._exhibit(entry, preview, self.state.cloud_theme(entry.accent_color, preview),
                            "云端灵伴 · 杭州高速直链", entry.tags)
        task = store.tasks.get(pet_id)
        if self._add_download_progress(bio, task, store, pet_id, "galleryStore"):
            return
        actions = FlowLayout(spacing=8)
        bio.addLayout(actions)
        hd = entry.variants.get("hd")
        standard = entry.variants.get("standard")
        if hd is not None:
            actions.addWidget(self._store_download_button(
                pet_id, "hd", hd, f"下载高清 {hd.fps}fps 版", primary=True,
            ))
        if standard is not None:
            actions.addWidget(self._store_download_button(
                pet_id, "standard", standard, "下载标准版", primary=hd is None,
            ))
        self._add_wallpaper_button(actions, pet_id)
        self._add_download_error(bio, task)

    def _add_wallpaper_button(self, actions, pet_id):
        asset = wallpaper_for_pet(pet_id)
        if asset is None:
            return
        wallpapers = getattr(self.hub, "wallpapers", None)
        busy = wallpapers is not None and wallpapers.active_pet_id == pet_id
        size = f"（{format_size(asset.size_bytes)}）" if asset.size_bytes else ""
        text = "壁纸下载中…" if busy else f"下载 4K 原画壁纸{size}"
        btn = self.button(
            text,
            MenuCommand("download_wallpaper", pet_id),
            name=f"galleryWallpaper_{pet_id}",
            symbol="download",
        )
        btn.setEnabled(not busy)
        btn.setToolTip(f"直连服务器下载 {asset.title}（{asset.resolution} 无损 PNG 原图，不压缩画质）")
        actions.addWidget(btn)

    def _store_download_button(self, pet_id, tier, variant, title, *, primary=False):
        size = f"（{format_size(variant.size_bytes)}）" if variant.size_bytes else ""
        suffix = "Hd" if tier == "hd" else "Std"
        return self.button(f"{title}{size}", lambda: self.store.download_variant(pet_id, tier),
                           name=f"galleryStoreDownload{suffix}_{pet_id}", symbol="download",
                           role="primary" if primary else "")

    def _add_download_progress(self, bio, task, controller, pet_id, prefix):
        if task is None or task.phase not in {"downloading", "extracting"}:
            return False
        dl_row = row(gap=6)
        bar = QProgressBar()
        bar.setObjectName(f"{prefix}Progress")
        bar.setAccessibleName("灵伴下载进度")
        if task.phase == "downloading" and task.bytes_total > 0:
            bar.setRange(0, 100)
            bar.setValue(min(100, int(task.bytes_downloaded * 100 / task.bytes_total)))
        else:
            bar.setRange(0, 0)
        dl_row.addWidget(bar, 1)
        dl_row.addWidget(self.button("取消", lambda: controller.cancel_download(pet_id),
                                     name=f"{prefix}Cancel", role="quiet"))
        bio.addLayout(dl_row)
        bio.addWidget(label(task.message, "caption", wrap=True))
        return True

    def _add_download_error(self, bio, task):
        if task is not None and task.phase == "error" and task.message:
            bio.addWidget(label(task.message, "warning", wrap=True))

    def _add_store_section(self, entries):
        store = self.store
        if not entries and not store.catalog_loading and not store.catalog_error:
            return
        heading = row()
        self.store_heading = label("云端灵伴商店", "heading")
        heading.addWidget(self.store_heading, 1)
        if store.catalog_error and not store.catalog_loading:
            heading.addWidget(self.button("重试连接", store.refresh_catalog, name="galleryStoreRetry",
                                          symbol="restore", role="quiet"))
        self.body.addLayout(heading)
        if store.catalog_loading:
            self.body.addWidget(label("加载中…", "caption"))
        elif store.catalog_error:
            self.body.addWidget(label(store.catalog_error, "warning", wrap=True))
        else:
            self.body.addWidget(label(f"{len(entries)} 只 · 可按需下载，不占安装包体积", "caption"))
        if entries:
            self._add_pet_grid(entries, cloud=True)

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
                status = "桌面使用中" if pet_id == self.state.pet_id else ("浏览中" if selected else "")
                if any(self._pack_updates(item)):
                    status = f"{status} · 有新版" if status else "有新版"
            card = PetChoiceButton(item, preview, self.theme, selected,
                                   lambda key=pet_id: self.hub.browse(key, keep_scroll=not cloud), status=status)
            if cloud:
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
        self.head.addWidget(self.button("随机动作", s.random_command, name="random", symbol="random"))
        self.head.addWidget(self.button("动作展示", MenuCommand("showcase"), name="showcase", symbol="showcase"))
        wallpaper_asset = wallpaper_for_pet(s.pet_id)
        if wallpaper_asset is not None:
            wallpapers = getattr(hub, "wallpapers", None)
            busy = wallpapers is not None and wallpapers.active_pet_id == s.pet_id
            wp_btn = self.button(
                "壁纸下载中…" if busy else "下载 4K 原画壁纸",
                MenuCommand("download_wallpaper", s.pet_id),
                name=f"actionsWallpaper_{s.pet_id}",
                symbol="download",
            )
            wp_btn.setEnabled(not busy)
            wp_btn.setToolTip(
                f"直连服务器下载 {wallpaper_asset.title}（{wallpaper_asset.resolution} 无损 PNG 原图，不压缩画质）"
            )
            self.head.addWidget(wp_btn)
        if not s.has_multiple_forms and s.app.multiform.engaged:
            self.head.addWidget(self.button("结束演出", MenuCommand("restore_form"), name="restore", symbol="restore"))
        if s.has_multiple_forms or s.sequences:
            self._form_and_sequence_controls()

        main = row(gap=10)
        self.body.addLayout(main)
        details_button = self.button("参数详解", s.toggle_command("menu_details_enabled"),
                                     name="actionDetails", role="quiet", checked=s.settings.menu_details_enabled)
        actions, group = self.group("动作目录", accessory=details_button)
        main.addWidget(actions, 3)
        if s.has_multiple_forms:
            group.addWidget(SegmentedPill((("current", "当前形态"), ("all", "全部形态")),
                                         "all" if hub.all_forms else "current",
                                         hub.choose_action_scope, key="action_scope"))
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
        item_height = max(27, self.fontMetrics().height() + 7)
        self.action_list.setFixedHeight(item_height * max(1, min(5, len(ids))) + 2)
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
        group.addWidget(self.action_list)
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
                self.compass.directionChosen.connect(lambda v: hub.manager.run(MenuCommand("look", v)))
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

    def _form_and_sequence_controls(self):
        s = self.state
        block = surface()
        clips = column(block, 10, 6)
        if s.has_multiple_forms:
            section = QWidget()
            section.setObjectName("formsSection")
            line = row(section)
            line.addWidget(label("形态", "caption"), 0, Qt.AlignmentFlag.AlignTop)
            flow = FlowLayout()
            for form in s.forms:
                flow.addWidget(self.button(form.label, MenuCommand("form", form.key),
                                           name=s.form_control_name(form.key), checked=form.key == s.form,
                                           elide=True))
            line.addLayout(flow, 1)
            clips.addWidget(section)
        if s.sequences:
            section = QWidget()
            section.setObjectName("sequencesSection")
            line = row(section)
            line.addWidget(label("演出", "caption"), 0, Qt.AlignmentFlag.AlignTop)
            flow = FlowLayout()
            for sequence in s.sequences:
                flow.addWidget(self.button(sequence.label, MenuCommand("sequence", sequence.key),
                                           name=f"sequence_{sequence.key}", symbol="actions", elide=True))
            line.addLayout(flow, 1)
            clips.addWidget(section)
        self.body.addWidget(block)

    def _select(self, index):
        item = self.action_list.item(index)
        if item is None:
            return
        action = item.data(Qt.ItemDataRole.UserRole)
        self.hub.selected_action = action
        text = self.state.action_detail(action)
        if self.state.settings.menu_details_enabled:
            spec = self.state.catalog.spec(action)
            text += f"。每帧 {min(spec.durations)}–{max(spec.durations)} 毫秒，末帧停留 {spec.hold_ms} 毫秒。"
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
            self.hub.manager.run(MenuCommand("action", action, target))

    def sync_direction(self):
        if self.compass:
            value = self.state.app._fixed_look_degrees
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
        font.setPixelSize(11)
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
        if s.has_voice:
            self._add_voice_settings()
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(9)
        self.body.addLayout(grid)
        wander, w = self.group("漫游与移动")
        reason = s.wander_reason
        self.setting(w, "自动闲逛", reason or "空闲时在屏幕内走动。", "wander_enabled")
        self.segments(w, "wander_intensity", INTENSITIES, cfg.wander_intensity, enabled=cfg.wander_enabled and not reason)
        w.addWidget(label("移动速度", "caption"))
        self.segments(w, "movement_speed", SPEEDS, cfg.movement_speed)
        w.addStretch()
        grid.addWidget(wander, 0, 0)
        mind, m = self.group("目光与自主")
        if s.any_gaze:
            gaze = self.setting(m, "鼠标注视", "目光随鼠标移动。" if s.gaze_here else "驻留形态暂停注视。", "gaze_enabled")
            gaze.setEnabled(s.gaze_here)
            self.segments(m, "gaze_mode", (("active", "移动时注视"), ("always", "始终注视")),
                          cfg.gaze_mode, enabled=cfg.gaze_enabled and s.gaze_here)
        paused = cfg.wander_enabled or (cfg.gaze_enabled and s.gaze_here and cfg.gaze_mode == "always")
        self.setting(m, "自主小动作", "闲逛或始终注视期间暂停。" if paused else "安静时偶尔做一个小动作。",
                     "autonomous_actions_enabled")
        if s.has_multiple_forms or s.catalog.has_transformations or s.catalog.has_sequences:
            self.setting(m, "自动切换形态", "按灵伴的演出间隔换形或巡游。", "auto_form_switch_enabled")
        if s.has_multiple_forms or s.catalog.has_transformations:
            m.addWidget(label("切换形态方式", "caption"))
            self.segments(m, "form_switch_mode", FORM_SWITCH_MODES, cfg.form_switch_mode)
        if s.catalog.has_audio:
            self.setting(m, "动作音效", "随动作播放灵伴的原声。", "sound_enabled")
        m.addStretch()
        grid.addWidget(mind, 0, 1)
        for col in (0, 1):
            grid.setColumnStretch(col, 1)
        keys, k = self.group("悬停数字快捷键")
        self.hook_status = label("", "accent")
        self.hook_status.setObjectName("hookStatus")
        self.setting(k, "启用数字键", "鼠标指向灵伴实体时，按数字键触发对应动作。", "hover_digits_enabled",
                     enabled=s.app._settings.hover_digits_enabled,
                     callback=lambda: hub.manager.run(MenuCommand("toggle", not s.app._settings.hover_digits_enabled,
                                                                  "hover_digits_enabled")))
        k.addWidget(self.hook_status)
        self.sync_hook()
        matrix = QGridLayout()
        matrix.setContentsMargins(0, 0, 0, 0)
        matrix.setSpacing(3)
        mapping = dict(s.catalog.digit_shortcut_labels())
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
        self.body.addWidget(keys)
        self.body.addStretch()

    def _add_voice_settings(self):
        cfg = self.state.settings
        preview = self.button("试听一句", MenuCommand("speak"), name="voice_preview", role="quiet")
        preview.setEnabled(cfg.voice_enabled or cfg.voice_subtitles_enabled)
        panel, layout = self.group("角色语音", accessory=preview)
        self.setting(layout, "播放语音", "", "voice_enabled")
        self.setting(layout, "左键点击说话", "轻点桌面灵伴时说一句话。", "voice_on_click_enabled")
        self.setting(layout, "语音字幕", "在灵伴上方显示对白。", "voice_subtitles_enabled")
        self.setting(layout, "互动自动说话", "在合适的互动或形态切换时播放语音。", "voice_autoplay_enabled")

        controls = row()
        controls.addWidget(label("语音音量"))
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setObjectName("voice_volume")
        slider.setAccessibleName("语音音量")
        slider.setRange(0, 100)
        slider.setTracking(False)
        slider.setValue(round(cfg.voice_volume * 100))
        theme = self.theme
        slider.setStyleSheet(f"""
            QSlider::groove:horizontal {{ height: 4px; border-radius: 2px; background: {theme.line}; }}
            QSlider::sub-page:horizontal {{ background: {theme.accent}; border-radius: 2px; }}
            QSlider::handle:horizontal {{
                background: {theme.accent}; width: 12px; margin: -5px 0; border-radius: 7px;
                border: 1px solid {theme.panel};
            }}
            QSlider::handle:horizontal:focus, QSlider::handle:horizontal:hover {{ border-color: {theme.text}; }}
        """)
        controls.addWidget(slider, 1)
        percentage = label(f"{slider.value()}%", "caption")
        percentage.setFixedWidth(percentage.fontMetrics().horizontalAdvance("100%") + 6)
        percentage.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        controls.addWidget(percentage)
        slider.sliderMoved.connect(lambda value: percentage.setText(f"{value}%"))

        def commit_volume(value):
            percentage.setText(f"{value}%")
            self.hub.manager.run(MenuCommand("voice_volume", value / 100))

        slider.valueChanged.connect(commit_volume)
        layout.addLayout(controls)
        self.body.addWidget(panel)

    def sync_hook(self):
        self.hook_status.setText(self.hub.manager.hook_status())


class DisplayPage(HubPage):
    def __init__(self, hub):
        super().__init__(hub, "显示、系统与关于")
        s, cfg = self.state, self.state.settings
        scales, layout = self.group("桌宠尺寸")
        self.segments(layout, "scale", [(p, f"{p}%\n{s.scale_label(p)}") for p in SCALES], cfg.scale_percent)
        layout.addWidget(label(f"{s.catalog.display_name} · {s.form_label} · 宽 × 高（像素）", "caption"))
        self.body.addWidget(scales)
        pair = row(gap=9)
        self.body.addLayout(pair)
        display, d = self.group("动画与窗口")
        d.addWidget(label("动画速度", "caption"))
        self.segments(d, "animation_speed", SPEEDS, cfg.animation_speed)
        if s.catalog.has_optional_effects:
            d.addWidget(label("特效质量", "caption"))
            self.segments(d, "effects_quality", (("full", "完整"), ("simplified", "精简")), cfg.effects_quality)
        self.setting(d, "始终置顶", "显示在其他普通窗口上方。", "always_on_top")
        d.addWidget(self.button("回到屏幕中央", MenuCommand("center"), name="center", symbol="center"))
        d.addStretch()
        pair.addWidget(display, 1)
        system, settings = self.group("系统与界面")
        settings.addWidget(label("界面主题", "caption"))
        self.segments(settings, "ui_theme", THEME_OPTIONS, cfg.ui_theme)
        startup = hub.manager.startup_enabled()
        self.setting(settings, "开机启动", "登录 Windows 后唤醒灵伴。", "startup_enabled", enabled=startup,
                     callback=lambda: hub.manager.run(MenuCommand("toggle", not startup, "startup_enabled")))
        self.setting(settings, "参数详解", "默认展开动作与浮窗说明。", "menu_details_enabled")
        settings.addStretch()
        pair.addWidget(system, 1)

        about = surface()
        self.about_card = about
        about.setObjectName("aboutCard")
        about_layout = column(about, 12, 6)
        identity = row(gap=10)
        mark = label("")
        mark.setPixmap(QIcon(str(resource_path("app.ico"))).pixmap(QSize(42, 42), self.devicePixelRatioF()))
        identity.addWidget(mark)
        brand = column(gap=2)
        brand.addWidget(label(f"{PRODUCT_NAME} v{PRODUCT_VERSION}", "heading"))
        badges = FlowLayout()
        for pet in s.snapshot.pets:
            badges.addWidget(label(pet.display_name, "tag"))
        brand.addLayout(badges)
        identity.addLayout(brand, 1)
        about_layout.addLayout(identity)
        links = row()
        links.addWidget(self.button("打开宠物目录", MenuCommand("open_pets_directory"), symbol="folder", role="quiet"))
        links.addWidget(self.button("第三方开源声明", hub.manager.open_notices, name="notices", symbol="book", role="quiet"))
        links.addStretch()
        about_layout.addLayout(links)
        self.body.addWidget(about)
        self.body.addStretch()
