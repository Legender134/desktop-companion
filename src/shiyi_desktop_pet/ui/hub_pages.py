"""The four control-room pages. Content comes from the published pet snapshot."""

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QListWidget, QListWidgetItem, QProgressBar, QStyle, QStyledItemDelegate,
    QStyleOptionViewItem, QWidget,
)

from ..menu_controller import MenuCommand
from ..models import ActionRole
from ..product import PRODUCT_NAME, PRODUCT_VERSION
from ..resource_locator import resource_path
from ..update_service import format_size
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
        self.head.addWidget(self.button("重新扫描", MenuCommand("refresh_pets"), name="rescan", symbol="restore", role="quiet"))
        self.head.addWidget(self.button("打开宠物目录", MenuCommand("open_pets_directory"), symbol="folder", role="quiet"))
        pet = s.snapshot.by_id(hub.browsing) or s.snapshot.by_id(s.pet_id) or s.snapshot.pets[0]
        hub.browsing = pet.pet_id
        active = s.pet_id == pet.pet_id
        exhibit = surface()
        exhibit.setObjectName("exhibit")
        exhibit.setMinimumHeight(244)
        plate = row(exhibit, 15)
        plate.setContentsMargins(11, 11, 15, 11)
        plate.addWidget(FigurePlate(s.preview(pet.pet_id), pet.display_name, s.theme(pet.pet_id)), 2)
        bio = column(gap=7)
        bio.addStretch(1)
        bio.addWidget(label("浏览中", "accent"))
        bio.addWidget(label(pet.display_name, "name"))
        description = label(pet.description, wrap=True)
        description.setObjectName("biography")
        bio.addWidget(description)
        facts = FlowLayout()
        for tag in capabilities(pet):
            facts.addWidget(label(tag, "tag"))
        bio.addLayout(facts)
        use = self.button("当前陪伴中" if active else "使用这只灵伴", MenuCommand("pet", pet.pet_id),
                          name="usePet", role="" if active else "primary",
                          symbol="check" if active else "actions")
        use.setEnabled(not active)
        action_row = row(gap=8)
        action_row.addWidget(use)
        hd_packs = getattr(s.app, "hd_packs", None)
        if hd_packs is not None:
            self._add_gallery_hd_controls(bio, action_row, hd_packs, pet)
        else:
            action_row.addStretch()
            bio.addLayout(action_row)
        bio.addStretch(1)
        plate.addLayout(bio, 3)
        self.body.addWidget(exhibit)
        collection = row()
        collection.addWidget(label("已收录的灵伴", "heading"), 1)
        collection.addWidget(label(f"{len(s.snapshot.pets)} 只", "caption"))
        self.body.addLayout(collection)
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(6)
        for i, item in enumerate(s.snapshot.pets):
            status = "桌面使用中" if item.pet_id == s.pet_id else ("浏览中" if item == pet else "")
            card = PetChoiceButton(item, s.preview(item.pet_id), self.theme, item == pet,
                                   lambda key=item.pet_id: hub.browse(key), status=status)
            grid.addWidget(card, i//4, i%4)
            grid.setColumnStretch(i%4, 1)
        self.body.addLayout(grid)
        if s.snapshot.issues:
            diagnostic = self.button(f"{len(s.snapshot.issues)} 个无效宠物包　{'收起' if hub.show_issues else '查看原因'}",
                                     hub.toggle_issues, name="issues", symbol="info")
            diagnostic.setStyleSheet(f"color: {self.theme.warning}; text-align: left")
            self.body.addWidget(diagnostic)
            if hub.show_issues:
                for issue in s.snapshot.issues:
                    self.body.addWidget(label(f"{issue.pet_directory.name} · {issue.message}", "warning", wrap=True))
        self.body.addStretch()

    def _add_gallery_hd_controls(self, bio, action_row, hd_packs, pet):
        s = self.state
        entry = hd_packs.entry_for(pet.pet_id)
        installed = hd_packs.is_installed(pet.pet_id)
        task = hd_packs.task_for(pet.pet_id)
        using_hd = pet.pet_id in s.settings.hd_pack_pets and installed

        if task.phase in {"downloading", "extracting"}:
            action_row.addStretch()
            bio.addLayout(action_row)
            dl_row = row(gap=6)
            bar = QProgressBar()
            bar.setObjectName("galleryHdProgress")
            if task.phase == "downloading" and task.bytes_total > 0:
                bar.setRange(0, 100)
                bar.setValue(min(100, int(task.bytes_downloaded * 100 / task.bytes_total)))
            else:
                bar.setRange(0, 0)
            dl_row.addWidget(bar, 1)
            if task.phase == "downloading":
                dl_row.addWidget(
                    self.button(
                        "取消",
                        lambda pid=pet.pet_id: hd_packs.cancel_download(pid),
                        name="galleryHdCancel",
                        role="quiet",
                    )
                )
            bio.addLayout(dl_row)
            bio.addWidget(label(task.message, "caption", wrap=True))
            return

        if installed:
            action_row.addWidget(
                self.button(
                    "删除高清包",
                    MenuCommand("hd_pack_remove", None, pet.pet_id),
                    name=f"galleryHdRemove_{pet.pet_id}",
                    role="quiet",
                )
            )
            action_row.addStretch()
            bio.addLayout(action_row)
            switch_row = row(gap=6)
            switch_row.addWidget(label("资源画质", "caption"))
            pill = SegmentedPill(
                (("default", "默认包"), ("hd", "高清 24fps")),
                "hd" if using_hd else "default",
                lambda mode, pid=pet.pet_id: self.hub.manager.run(
                    MenuCommand("hd_pack_mode", mode == "hd", pid)
                ),
                key=f"gallery_hd_mode_{pet.pet_id}",
            )
            switch_row.addWidget(pill, 1)
            bio.addLayout(switch_row)
            return

        if entry is not None:
            size_hint = f" · {format_size(entry.size_bytes)}" if entry.size_bytes else ""
            action_row.addWidget(
                self.button(
                    f"下载高清包（{entry.fps}fps{size_hint}）",
                    lambda pid=pet.pet_id: hd_packs.download_pack(pid),
                    name=f"galleryHdDownload_{pet.pet_id}",
                    symbol="download",
                )
            )
        action_row.addStretch()
        bio.addLayout(action_row)
        if task.phase == "error" and task.message:
            bio.addWidget(label(task.message, "warning", wrap=True))


class ActionsPage(HubPage):
    _FORM_LABEL_ROLE = Qt.ItemDataRole.UserRole + 1

    def __init__(self, hub):
        super().__init__(hub, "动作与罗盘")
        s = self.state
        self.head.addWidget(self.button("随机动作", s.random_command, name="random", symbol="random"))
        self.head.addWidget(self.button("动作展示", MenuCommand("showcase"), name="showcase", symbol="showcase"))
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
