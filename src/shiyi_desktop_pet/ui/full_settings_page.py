"""Live per-pet tuning controls for the companion hub."""

from __future__ import annotations

from collections import defaultdict

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import QComboBox, QFrame, QLineEdit, QWidget

from ..menu_controller import MenuCommand
from .hub_pages import HubPage
from .theme import PET_ACCENTS, accessible_ink, combo_box_stylesheet
from .tuning_widgets import _ActionRow, _DistributionBar, _FormRow, _MatrixLine
from .widgets import CENTER, ElidedLabel, Portrait, SpiritPillButton, column, label, row, surface


def _retire(widget):
    # Hiding a focused spin box can commit its pending text. Block the
    # controls themselves before hide(), not just their containing row.
    widget.blockSignals(True)
    for control in widget.findChildren(QWidget):
        control.blockSignals(True)
    widget.hide()
    widget.setParent(None)
    widget.deleteLater()


def _percentages(weights):
    """Round a complete pool to integer percentages that add up to 100."""
    total = sum(weights.values())
    if total == 0:
        return dict.fromkeys(weights, 0)
    shares = {key: divmod(100 * weight, total) for key, weight in weights.items()}
    result = {key: whole for key, (whole, _) in shares.items()}
    by_remainder = sorted(shares, key=lambda key: shares[key][1], reverse=True)
    for key in by_remainder[:100 - sum(result.values())]:
        result[key] += 1
    return result


_FILTERS = (
    ("all", "全部"),
    ("interaction", "互动"),
    ("movement", "位移与疾行"),
    ("audio", "仅看有音效"),
    ("custom", "仅看已修改 ●"),
)
_QUICK_PETS = ("ziling", "songyu", "nangongwan", "shiyi")


class FullSettingsPage(HubPage):
    """Keep controls mounted while remote overrides and slider previews arrive."""

    def __init__(self, hub):
        super().__init__(hub, "高级调校")
        self.setAccessibleName("高级调校")
        self.tuning = hub.tuning
        self._dragging = False
        self._sync_timer = QTimer(self)
        self._sync_timer.setSingleShot(True)
        self._sync_timer.setInterval(16)
        self._sync_timer.timeout.connect(self._sync_overrides)
        self.target_id = None
        self.catalog = None
        self._mount = None
        self.target_theme = self.theme
        self._hovered_form = ""
        self.form_names = {}
        self.form_colors = {}
        self.form_guard = None
        self.form_rows = {}
        self.action_rows = []
        self._visible_rows = []
        self.matrix_header = None
        self._quick_filter = "all"
        self._hide_fixed = False
        _retire(self.head.takeAt(0).widget())
        self.body.removeItem(self.head)
        self.body.setSpacing(10)
        self._make_target_header()
        self._make_empty_state()
        self.forms_frame, self.forms_layout = self.group("形态轮换权重", gap=3)
        self.body.addWidget(self.forms_frame)
        self.single_form = ElidedLabel("", "caption")
        self.single_form.setObjectName("tuningSingleFormNotice")
        self.single_form.setContentsMargins(8, 2, 8, 2)
        self.body.addWidget(self.single_form)
        self._make_matrix()
        self.body.addStretch()
        self.sync()

    def _make_empty_state(self):
        self.empty_target = surface()
        self.empty_target.setObjectName("tuningEmptyTarget")
        contents = column(self.empty_target, 10, 6)
        contents.addWidget(label("暂无可配置的灵伴，请先前往灵伴馆安装资源", "caption", wrap=True))
        links = row()
        links.addWidget(self.button("前往灵伴馆", lambda: self.hub.show_page("gallery"),
                                    name="tuningOpenGallery", symbol="gallery"))
        links.addStretch()
        contents.addLayout(links)
        self.body.addWidget(self.empty_target)

    def small_button(self, symbol, callback, name, text):
        button = self.button("", callback, name=name, role="quiet", symbol=symbol)
        button.setFixedSize(25, 27)
        button.setIconSize(QSize(15, 15))
        button.setProperty("tuningSymbol", symbol)
        button.setAccessibleName(text)
        button.setToolTip(text)
        return button

    def _compact_button(self, text, callback, *, name, checked=None, role="", symbol="",
                        confirm_text=None, confirm_key=None):
        button = self.button(text, callback, name=name, checked=checked, role=role, symbol=symbol,
                             confirm_text=confirm_text, confirm_key=confirm_key)
        font = button.font()
        font.setPixelSize(12)
        probe = max((text, confirm_text or ""), key=lambda t: QFontMetrics(font).horizontalAdvance(t))
        width = max(38, QFontMetrics(font).horizontalAdvance(probe) + (31 if symbol else 16))
        button.setFixedSize(width, 25)
        button.setProperty("tuningCompact", True)
        if symbol:
            button.setIconSize(QSize(12, 12))
        return button

    def _pills(self, options, prefix, select, *, symbols=None):
        contents = row(gap=3)
        buttons = {}
        for value, text in options:
            button = self._compact_button(text, lambda key=value: select(key), name=f"{prefix}_{value}",
                                          checked=False, symbol=(symbols or {}).get(value, ""))
            buttons[value] = button
            contents.addWidget(button)
        return contents, buttons

    def _make_target_header(self):
        header = surface()
        header.setObjectName("tuningTarget")
        header_layout = column(header, 10, 6)
        identity = row(gap=9)
        self.avatar = Portrait(None, "", self.theme, 42)
        identity.addWidget(self.avatar)
        details = column(gap=2)
        self.pet_name = ElidedLabel("", "heading")
        self.pet_name.setObjectName("tuningPetName")
        details.addWidget(self.pet_name)
        self.stats = ElidedLabel("", "caption")
        self.stats.setObjectName("tuningPetStats")
        details.addWidget(self.stats)
        identity.addLayout(details, 1)
        self.voice_link = self.button("语音设置", lambda: self.hub.show_page("behavior"),
                                      name="tuningOpenVoice", role="quiet", symbol="volume")
        self.voice_link.setToolTip("前往「行为与声音」管理语音与字幕")
        identity.addWidget(self.voice_link)
        self.reset_pet_button = self.button("恢复此灵伴默认", self._reset_pet,
                                            name="tuningResetPet", role="quiet", symbol="restore",
                                            confirm_text="再点恢复", confirm_key="tuningResetPet")
        identity.addWidget(self.reset_pet_button)
        header_layout.addLayout(identity)

        self.target_picker = QWidget()
        self.target_layout = row(self.target_picker, 4)
        self.target_buttons = {}
        self._picker_signature = None
        header_layout.addWidget(self.target_picker)
        self.body.addWidget(header)
        self.target_header = header

    def _sync_target_picker(self):
        pets = self.state.snapshot.pets if self.catalog is not None else ()
        priority = {key: index for index, key in enumerate(_QUICK_PETS)}
        pets = tuple(sorted(pets, key=lambda pet: priority.get(pet.pet_id, len(priority))))
        signature = tuple((pet.pet_id, pet.display_name) for pet in pets)
        if signature != self._picker_signature:
            self._picker_signature = signature
            while self.target_layout.count():
                _retire(self.target_layout.takeAt(0).widget())
            self.target_buttons.clear()
            for pet_id, title in signature:
                button = self.button(title, lambda key=pet_id: self.choose_target(key),
                                     name=f"tuningTarget_{pet_id}", checked=False, elide=True)
                button.setFixedHeight(25)
                button.setToolTip(title)
                button.setProperty("tuningCompact", True)
                self.target_layout.addWidget(button, 1)
                self.target_buttons[pet_id] = button
        for pet_id, button in self.target_buttons.items():
            button.setChecked(pet_id == self.target_id)
        self.target_picker.setVisible(bool(signature))

    def _make_matrix(self):
        matrix, contents = self.group("动作权重与音效", gap=5)
        self.matrix = matrix
        matrix.setObjectName("tuningMatrix")

        self.global_mute = QFrame()
        self.global_mute.setObjectName("tuningGlobalMute")
        warning = row(self.global_mute)
        warning.setContentsMargins(7, 2, 4, 2)
        warning.addWidget(label("全局声音已关闭", "warning"), 1)
        enable = self.button("一键开启全局声音", MenuCommand("toggle", True, "sound_enabled"),
                             name="tuningEnableSound", role="quiet")
        enable.setProperty("tuningCompact", True)
        warning.addWidget(enable)
        contents.addWidget(self.global_mute)

        filter_bar = row(gap=7)
        self.form_filter = QComboBox()
        self.form_filter.setObjectName("tuningFormFilter")
        self.form_filter.setAccessibleName("按形态筛选动作")
        self.form_filter.setFixedWidth(103)
        self.form_filter.setFixedHeight(25)
        self.form_filter.currentIndexChanged.connect(self._update_filters)
        filter_bar.addWidget(self.form_filter)
        pills, self.quick_buttons = self._pills(_FILTERS, "tuningFilter", self._select_quick_filter,
                                               symbols={"audio": "note_on"})
        self.quick_buttons["all"].setChecked(True)
        filter_bar.addLayout(pills)
        filter_bar.addStretch()
        contents.addLayout(filter_bar)

        edit_bar = row(gap=4)
        self.search = QLineEdit()
        self.search.setObjectName("tuningSearch")
        self.search.setAccessibleName("搜索动作")
        self.search.setPlaceholderText("搜索动作名称")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(90)
        self.search.setFixedHeight(26)
        self.search.textChanged.connect(self._update_filters)
        edit_bar.addWidget(self.search, 1)
        self.batch_buttons = {}
        confirm_labels = {"mute": "再点静音", "weights": "再点重置", "defaults": "再点恢复"}
        for key, title in (("unmute", "全部开声"), ("mute", "全部静音"),
                           ("weights", "重置权重"), ("defaults", "全部恢复默认")):
            button = self._compact_button(
                title, lambda k=key: self._batch(k), name=f"tuningBatch_{key}",
                confirm_text=confirm_labels.get(key), confirm_key=f"tuningBatch_{key}",
            )
            edit_bar.addWidget(button)
            self.batch_buttons[key] = button
        contents.addLayout(edit_bar)

        scope_row = row(gap=8)
        self.filter_scope = label("", "caption", wrap=True)
        self.filter_scope.setObjectName("tuningFilterScope")
        scope_row.addWidget(self.filter_scope, 1)
        self.hide_fixed_btn = self._compact_button(
            "隐藏固定动作", self._toggle_hide_fixed, name="tuningHideFixed", checked=False, role="quiet",
        )
        self.hide_fixed_btn.setToolTip("隐藏常驻待机、起落衔接、换形过渡等不可调权重的系统动作")
        scope_row.addWidget(self.hide_fixed_btn)
        contents.addLayout(scope_row)
        contents.addWidget(label("动作权重和单独静音适用于当前角色的所有实例。", "caption", wrap=True))

        self.rows_frame = QWidget()
        self.rows_layout = column(self.rows_frame, gap=0)
        contents.addWidget(self.rows_frame)
        self.empty = label("没有符合筛选条件的动作", "caption")
        self.empty.setObjectName("tuningNoResults")
        self.empty.setAlignment(CENTER)
        self.empty.setMinimumHeight(40)
        contents.addWidget(self.empty)
        self.body.addWidget(matrix)

    def _reset_pet(self):
        if not self._has_current_target():
            return
        self.form_guard.hide()
        self.tuning.reset_pet(self.target_id)

    def choose_target(self, pet_id):
        if pet_id != self.target_id and self.tuning is not None and self.tuning.catalog(pet_id) is not None:
            self.hub.tuning_target = pet_id
            live = self.state.instance_for_pet(pet_id)
            if live is not None and live.instance_id != self.state.instance_id:
                self.hub.select_instance(live.instance_id)
                return
            self.sync()
            self.hub.update_tuning_badge()

    def _has_current_target(self):
        return self.catalog is not None and self.tuning.catalog(self.target_id) is self.catalog

    def bind_target(self, callback, *args):
        """Bind a row action to this mounting, even across A -> B -> A."""
        catalog, mount = self.catalog, self._mount

        def invoke(*values):
            if (self._mount is mount and self.catalog is catalog
                    and self.hub.scroll.widget() is self):
                callback(*args, *values)

        return invoke

    def _retire_target(self):
        self._sync_timer.stop()
        self._dragging = False
        self._form_state = self._filter_state = None
        self._pool_states = {}
        self._pools = defaultdict(list)
        self._shares = {}
        self._masses = {}
        self._row_states = {}
        self._mount = None
        self._clear_forms()
        self._clear_action_rows()

    def _set_target_available(self, available):
        self.empty_target.setVisible(not available)
        for group in (self.target_header, self.matrix, self.forms_frame, self.single_form):
            group.setEnabled(available)
            if not available:
                group.hide()

    def _clear_target(self):
        self._retire_target()
        self.catalog = self.target_id = None
        self.form_names.clear()
        self.form_colors.clear()
        self._sync_target_picker()
        with QSignalBlocker(self.form_filter), QSignalBlocker(self.search):
            self.form_filter.clear()
            self.search.clear()
        self._quick_filter = "all"
        self._hide_fixed = False
        self.hide_fixed_btn.setChecked(False)
        for key, button in self.quick_buttons.items():
            button.setChecked(key == "all")
        self.avatar.preview = None
        self.avatar.name = ""
        self.avatar.setAccessibleName("")
        self.pet_name.setText("")
        self.stats.setText("")
        self.single_form.setText("")
        self.filter_scope.clear()
        self.reset_pet_button.setEnabled(False)
        self.voice_link.setVisible(False)
        for button in self.batch_buttons.values():
            button.setEnabled(False)
        self._set_target_available(False)

    def _rebuild_target(self, catalog):
        self._retire_target()
        self._mount = object()
        self.catalog = catalog
        self.target_id = pet_id = catalog.pet.pet_id
        forms = tuple(sorted(catalog.pet.forms, key=lambda form: form.key != catalog.pet.default_form))
        self.form_names = {form.key: form.label for form in forms}
        self.form_colors = self._form_colors()
        self.avatar.preview = self.state.preview(pet_id)
        self.avatar.theme = self.target_theme
        self.avatar.name = catalog.pet.display_name
        self.avatar.setAccessibleName(catalog.pet.display_name)
        self.avatar.update()
        self.pet_name.setText(f"高级调校 · {catalog.pet.display_name}")
        self._sync_target_picker()
        self._picker_snapshot = self.state.snapshot
        self._audio_count = sum(action.audio_path is not None for action in catalog.pet.actions)

        multi = len(forms) > 1
        self.forms_frame.setVisible(multi)
        self.single_form.setVisible(not multi)
        self.single_form.setText(f"{catalog.pet.display_name}为单形态常驻灵伴，已自动精简形态权重区")
        self._rebuild_forms()

        selected_form = self.form_filter.currentData()
        with QSignalBlocker(self.form_filter):
            self.form_filter.clear()
            self.form_filter.addItem("全部形态", "")
            self.form_filter.addItem("当前形态", "*")
            for form in forms:
                self.form_filter.addItem(form.label, form.key)
            self.form_filter.setCurrentIndex(max(0, self.form_filter.findData(selected_form)))
            self.form_filter.setVisible(multi)
        self._rebuild_rows()
        for item in self.action_rows:
            entry = item.entry
            if entry.bucket is not None:
                self._pools[entry.form, entry.bucket].append(item)

    def _clear_forms(self):
        self.form_guard = self.distribution = self.locked_notice = None
        self.rotation_buttons = {}
        self.transition_buttons = {}
        self.form_rows.clear()
        self._hovered_form = ""
        if self.forms_layout.count() > 1:
            _retire(self.forms_layout.takeAt(1).widget())
        if self.forms_layout.itemAt(0).count() > 1:
            _retire(self.forms_layout.itemAt(0).takeAt(1).widget())

    def _rebuild_forms(self):
        modes_frame = QWidget()
        modes = row(modes_frame, gap=5)
        rotation, self.rotation_buttons = self._pills(
            (("auto", "自动轮换"), ("locked", "锁定当前形态")), "tuningRotation", self.bind_target(self._set_rotation)
        )
        transition, self.transition_buttons = self._pills(
            (("transition", "完整过渡"), ("instant", "直接切换")), "tuningTransition", self.bind_target(self._set_transition)
        )
        modes.addLayout(rotation)
        modes.addLayout(transition)
        equal = self._compact_button("恢复均等", self.bind_target(self._reset_equal_forms),
                                     name="tuningEqualizeForms", role="quiet")
        modes.addWidget(equal)
        self.forms_layout.itemAt(0).addWidget(modes_frame)

        form_content = QWidget()
        form_layout = column(form_content, gap=2)
        form_layout.addWidget(label("形态权重适用于当前角色的所有实例，轮换偏好适用于全部灵伴。", "caption",
                                    wrap=True))
        self.locked_notice = label("当前已锁定形态，下方权重将在开启自动轮换后生效", "caption")
        self.locked_notice.setObjectName("tuningLockedNotice")
        form_layout.addWidget(self.locked_notice)
        self.distribution = _DistributionBar()
        self.distribution.formHovered.connect(self._highlight_form)
        form_layout.addWidget(self.distribution)
        for key, name in self.form_names.items():
            item = _FormRow(self, key, name, self.form_colors[key])
            item.formHovered.connect(self._highlight_form)
            self.form_rows[key] = item
            form_layout.addWidget(item)
        self.form_guard = label("至少保留 1 个轮换形态；固定单形态请点上方「锁定」", "warning")
        self.form_guard.setObjectName("tuningFormGuard")
        self.form_guard.hide()
        form_layout.addWidget(self.form_guard)
        self.forms_layout.addWidget(form_content)

    def _clear_action_rows(self):
        self.action_rows.clear()
        self._visible_rows.clear()
        self.matrix_header = None
        while self.rows_layout.count():
            _retire(self.rows_layout.takeAt(0).widget())

    def _rebuild_rows(self):
        headers = tuple(label(title, "caption") for title in ("动作名称", "所属形态", "音效", "触发权重", "触发概率", "操作"))
        headers[4].setToolTip("同形态、同调度池内的相对概率占比（总计 100%）。实际触发还受方向、空间与冷却约束。")
        for index in (2, 4, 5):
            headers[index].setAlignment(CENTER)
        self.matrix_header = _MatrixLine(headers, len(self.form_names) > 1, header=True)
        self.rows_layout.addWidget(self.matrix_header)
        order = {key: index for index, key in enumerate(self.form_names)}
        kinds = {"interaction": 0, "move": 1, "burst": 2}
        for entry in sorted(self.catalog.rows,
                            key=lambda item: (order.get(item.form, len(order)), kinds.get(item.role, 3))):
            item = _ActionRow(self, entry)
            self.action_rows.append(item)
            self.rows_layout.addWidget(item)

    def _highlight_form(self, key):
        if self.distribution is None or key == self._hovered_form:
            return
        previous = self._hovered_form
        self._hovered_form = key
        self.distribution.highlight(key)
        for affected in (previous, key):
            if affected in self.form_rows:
                item = self.form_rows[affected]
                item.setProperty("tuningHighlighted", affected == key)
                item.style().unpolish(item)
                item.style().polish(item)
                item.update()

    def _set_rotation(self, mode):
        if self._has_current_target() and self.target_id == self.state.pet_id:
            self.hub.run(MenuCommand("toggle", mode == "auto", "auto_form_switch_enabled"))

    def _set_transition(self, mode):
        if self._has_current_target() and self.target_id == self.state.pet_id:
            self.hub.run(MenuCommand("form_switch_mode", mode))

    def _reset_equal_forms(self):
        if not self._has_current_target():
            return
        self.form_guard.hide()
        self.tuning.edit(self.target_id, form_weights=dict.fromkeys(self.catalog.form_defaults))

    def change_form(self, key, weight, defer):
        if not self._has_current_target() or key not in self.form_rows:
            return
        overrides = self.tuning.overrides(self.target_id)
        proposed = self.catalog.form_defaults | overrides.form_weights
        edits = {}
        if not any(proposed.values()):
            # An all-zero INI is presented using the same defaults as the runtime.
            edits = dict.fromkeys(proposed)
            proposed = self.catalog.form_defaults.copy()
        proposed[key] = self.catalog.form_defaults[key] if weight is None else weight
        clamped = not any(proposed.values())
        if clamped:
            weight = 1
        self.form_guard.setVisible(clamped)
        edits[key] = weight
        first_move = defer and not self._dragging
        self._dragging = defer
        self.tuning.edit(self.target_id, form_weights=edits, defer=defer)
        if first_move:
            self._sync_forms(self.tuning.overrides(self.target_id))
        # A clamped value can equal the existing value and emit no change.
        if clamped:
            self.form_rows[key].weight.set_value(1)

    def toggle_audio(self, entry):
        if not self._has_current_target():
            return
        overrides = self.tuning.overrides(self.target_id)
        mute = not all(key in overrides.muted_actions for key in entry.audio_ids)
        self.tuning.edit(self.target_id, muted_actions=dict.fromkeys(entry.ids, mute))

    def change_weight(self, entry, value, defer):
        if not self._has_current_target():
            return
        self._dragging = defer
        self.tuning.edit(self.target_id, action_weights=dict.fromkeys(entry.ids, value), defer=defer)

    def reset_action(self, entry):
        if not self._has_current_target():
            return
        self.tuning.edit(self.target_id, action_weights=dict.fromkeys(entry.ids),
                         muted_actions=dict.fromkeys(entry.ids, False))

    def preview(self, entry):
        if not self._has_current_target() or self.target_id != self.state.pet_id:
            return
        action = entry.ids[0]
        if entry.command_kind == "action" and entry.fixed_label:
            self.hub.run(MenuCommand("preview_action", action))
            return
        target = None
        if entry.command_kind == "action" and entry.form in self.state.catalog.forms_for_action(action):
            target = entry.form
        self.hub.run(MenuCommand(entry.command_kind, action, target))

    def _toggle_hide_fixed(self):
        if not self._has_current_target():
            return
        self._hide_fixed = not self._hide_fixed
        self.hide_fixed_btn.setChecked(self._hide_fixed)
        self._update_filters()

    def _select_quick_filter(self, key):
        if not self._has_current_target():
            return
        self._quick_filter = key
        for value, button in self.quick_buttons.items():
            button.setChecked(value == key)
        self._update_filters()

    def _filter_signature(self):
        return (self.form_filter.currentData(), self.state.form if self.form_filter.currentData() == "*" else "",
                self.search.text().strip().casefold(), self._quick_filter, self._hide_fixed)

    def _update_filters(self):
        if not self._has_current_target():
            return
        self._filter_state = self._filter_signature()
        scope = self.form_filter.currentData()
        if scope == "*":
            scope = self.state.form if self.state.pet_id == self.target_id else self.catalog.pet.default_form
        needle = self.search.text().strip().casefold()
        visible_rows = []
        for item in self.action_rows:
            entry = item.entry
            matches = (not scope or scope == entry.form) and (
                not needle or needle in entry.label.casefold() or any(needle in key.casefold() for key in entry.ids)
            )
            if self._quick_filter == "audio":
                matches = matches and bool(entry.audio_ids)
            elif self._quick_filter == "movement":
                matches = matches and entry.role in {"move", "burst", "flight"}
            elif self._quick_filter == "interaction":
                matches = matches and entry.role == "interaction"
            elif self._quick_filter == "custom":
                matches = matches and item.modified
            if self._hide_fixed:
                matches = matches and (item.weight is not None)
            if item.isHidden() == matches:
                item.setVisible(matches)
            if matches:
                visible_rows.append(item)
        self.empty.setVisible(not visible_rows)
        self._visible_rows = visible_rows
        batch_scope = self.target_id, self._filter_state, tuple(item.entry.ids for item in visible_rows)
        for key in self.batch_buttons:
            self.hub.arm_store.set_scope(f"tuningBatch_{key}", batch_scope)
        self.filter_scope.setText(f"当前显示 {len(visible_rows)} / {len(self.action_rows)} 项，批量操作仅影响当前显示项")
        audio = any(item.entry.audio_ids for item in visible_rows)
        weights = any(item.weight is not None for item in visible_rows)
        self.batch_buttons["mute"].setEnabled(audio)
        self.batch_buttons["unmute"].setEnabled(audio)
        self.batch_buttons["weights"].setEnabled(weights)
        self.batch_buttons["defaults"].setEnabled(audio or weights)

    def _batch(self, kind):
        if not self._has_current_target() or not self._visible_rows:
            return
        actions = tuple(self._visible_rows)
        weights = {
            key: None for item in actions if item.weight is not None for key in item.entry.ids
        } if kind in {"weights", "defaults"} else {}
        muted = {
            key: kind == "mute" for item in actions if item.entry.audio_ids for key in item.entry.ids
        } if kind in {"mute", "unmute", "defaults"} else {}
        self.tuning.edit(self.target_id, action_weights=weights, muted_actions=muted)

    def _form_colors(self):
        return {
            key: accessible_ink(
                PET_ACCENTS.get(self.target_id, {}).get(key, self.target_theme.raw_accent),
                self.target_theme.panel,
            )
            for key in self.form_names
        }

    def _update_target_colors(self):
        self.form_colors = self._form_colors()
        self.avatar.theme = self.target_theme
        self.avatar.update()
        for key, item in self.form_rows.items():
            item.set_tint(self.form_colors[key])
        for item in self.action_rows:
            item.form_dot.set_tint(self.form_colors.get(item.entry.form, self.theme.accent))

    def _apply_theme(self, theme):
        self.theme = theme
        for button in self.findChildren(SpiritPillButton):
            button.set_theme(theme)
        self.setStyleSheet(f"""
            QPushButton[tuningCompact="true"] {{ padding: 2px 6px; font-size: 12px; }}
            QLabel[tuningWeightStatus="true"] {{ padding: 0 8px; border-radius: 6px; }}
            QFrame[tuningFormRow="true"], QFrame[tuningMatrixRow="true"] {{
                border: none; border-bottom: 1px solid {theme.line};
            }}
            QFrame[tuningMatrixRow="true"]:hover, QFrame[tuningFormRow="true"]:hover,
            QFrame[tuningHighlighted="true"] {{ background: {theme.tint}; }}
            QFrame[tuningMatrixHeader="true"] {{ background: {theme.elevated}; border-radius: 4px; }}
            QFrame#tuningGlobalMute {{
                background: {theme.warning_bg}; border: 1px solid {theme.warning_line}; border-radius: 5px;
            }}
            QFrame#tuningGlobalMute QPushButton {{ color: {theme.warning}; }}
            {combo_box_stylesheet(theme)}
            QSpinBox, QLineEdit {{
                background: {theme.canvas}; border: 1px solid {theme.line}; border-radius: 4px;
                padding: 2px 5px; font-size: 12px;
            }}
            QComboBox {{ border-radius: 4px; padding: 2px 5px; font-size: 12px; }}
            QSpinBox::up-arrow, QSpinBox::down-arrow {{ image: none; }}
            QSpinBox:focus, QLineEdit:focus {{ border-color: {theme.accent}; }}
            QSlider::groove:horizontal {{ height: 4px; border-radius: 2px; background: {theme.line}; }}
            QSlider::sub-page:horizontal {{ background: {theme.accent}; border-radius: 2px; }}
            QSlider::handle:horizontal {{
                background: {theme.accent}; width: 10px; margin: -4px 0; border-radius: 5px;
                border: 1px solid {theme.panel};
            }}
            QSlider::handle:horizontal:hover, QSlider::handle:horizontal:focus {{ border-color: {theme.text}; }}
        """)

    def overrides_changed(self):
        if self._dragging:
            if not self._sync_timer.isActive():
                self._sync_timer.start()
        else:
            self._sync_overrides()

    def _finish_drag(self):
        self._dragging = False
        if self._sync_timer.isActive():
            self._sync_overrides()

    def submit_pending(self):
        self._finish_drag()
        if self.tuning is not None:
            submit = getattr(self.tuning, "submit_deferred", None) or self.tuning.flush
            submit()

    def flush_pending(self):
        self._finish_drag()
        if self.tuning is not None:
            self.tuning.flush()

    def sync(self):
        active = self.state.pet_id
        catalog = None if self.tuning is None else (
            self.tuning.catalog(self.hub.tuning_target) or self.tuning.catalog(active)
        )
        settings = self.state.settings
        context = (active, self.state.form, self.hub.theme, id(self.state.snapshot),
                   settings.sound_enabled, settings.auto_form_switch_enabled, settings.form_switch_mode)
        if self._dragging and catalog is self.catalog and context == self._context:
            self.overrides_changed()
            return
        self._context = context
        self.hub.arm_store.set_scope("tuningResetPet", catalog.pet.pet_id if catalog else None)
        self.target_theme = self.state.theme(catalog.pet.pet_id if catalog is not None else None)
        theme_changed = getattr(self, "_styled_theme", None) != self.target_theme
        if theme_changed:
            self._styled_theme = self.target_theme
            self._apply_theme(self.target_theme)
        if catalog is None:
            self._clear_target()
            return
        self._set_target_available(True)
        self.target_header.show()
        self.matrix.show()
        if catalog is not self.catalog:
            self._rebuild_target(catalog)
        else:
            if self._picker_snapshot is not self.state.snapshot:
                self._picker_snapshot = self.state.snapshot
                self._sync_target_picker()
            self.avatar.set_preview(self.state.preview(self.target_id))
            if theme_changed:
                self._update_target_colors()

        self.global_mute.setVisible(not settings.sound_enabled)
        is_active = self.target_id == active
        self.voice_link.setVisible(self.catalog.pet.has_voice and self.state.instance is not None)
        for key, button in self.rotation_buttons.items():
            button.setChecked(settings.auto_form_switch_enabled == (key == "auto"))
            button.setEnabled(is_active)
            button.setToolTip("" if is_active else "使用此灵伴后可调整当前轮换模式")
        for key, button in self.transition_buttons.items():
            button.setChecked(settings.form_switch_mode == key)
            button.setEnabled(is_active)
            button.setToolTip("" if is_active else "使用此灵伴后可调整当前切换方式")
        self.locked_notice.setVisible(is_active and not settings.auto_form_switch_enabled)

        self._sync_overrides()

    def _sync_forms(self, overrides):
        signature = overrides.form_weights, self.target_theme
        if signature == self._form_state:
            return
        self._form_state = signature
        form_weights = self.catalog.form_defaults | overrides.form_weights
        if not any(form_weights.values()):
            form_weights = self.catalog.form_defaults
        form_shares = _percentages(form_weights)
        self.distribution.set_distribution(
            (key, item.display_name, form_weights[key], form_shares[key], self.form_colors[key])
            for key, item in self.form_rows.items()
        )
        for key, item in self.form_rows.items():
            item.sync(form_weights[key], form_shares[key], key in overrides.form_weights)

    def _sync_overrides(self):
        self._sync_timer.stop()
        if not self._has_current_target():
            return
        self.hub.update_tuning_badge()
        overrides = self.tuning.overrides(self.target_id)
        settings = self.state.settings
        is_active = self.target_id == self.state.pet_id
        text = (f"{len(self.form_names)} 种形态 · {len(self.catalog.pet.actions)} 个动作 · "
                f"{self._audio_count} 个有声 · {overrides.count} 项自定义")
        if not is_active:
            text += " · 实时控制召唤到桌面后可用"
        self.stats.setText(text)
        self.reset_pet_button.setEnabled(overrides.count > 0)
        self._sync_forms(overrides)

        self._compute_pools(overrides, settings)
        modified_changed = False
        for item in self.action_rows:
            entry = item.entry
            weights = self._weights[entry.form]
            mass, share = self._masses.get(item, 0), self._shares.get(item, 0)
            signature = (
                tuple((weights.get(key), key in overrides.action_weights, key in overrides.muted_actions)
                      for key in entry.ids),
                bool(mass), share, is_active,
                (settings.sound_enabled, self.target_theme) if item.audio is not None else None,
            )
            if self._row_states.get(item) == signature:
                continue
            self._row_states[item] = signature
            previous = item.modified
            item.sync(weights, overrides, mass, share, is_active, settings.sound_enabled, self.target_theme)
            modified_changed |= previous != item.modified
        if self._filter_state != self._filter_signature() or (modified_changed and self._quick_filter == "custom"):
            self._update_filters()

    def _compute_pools(self, overrides, settings):
        self._weights = {
            form: self.catalog.defaults_for(form) | overrides.action_weights for form in self.form_names
        }
        # Form overrides affect transition eligibility, including when the
        # first or last override is added or removed.
        form_mask = tuple((key, value > 0) for key, value in overrides.form_weights.items())
        for pool, items in self._pools.items():
            # Script weights may also depend on their underlying entry clips.
            weights = overrides.action_weights if pool[1].startswith("script:") else tuple(
                overrides.action_weights.get(key) for item in items for key in item.entry.ids
            )
            signature = settings.auto_form_switch_enabled, form_mask, weights
            if self._pool_states.get(pool) == signature:
                continue
            self._pool_states[pool] = signature
            masses = {
                item: self.catalog.pool_weight(
                    item.entry, overrides, auto_form_switch_enabled=settings.auto_form_switch_enabled
                ) for item in items
            }
            self._masses.update(masses)
            self._shares.update(_percentages(masses))
