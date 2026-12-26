"""Painted controls and shared row layout for per-pet tuning."""

from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QFrame, QSizePolicy, QSlider, QSpinBox, QStyle, QStyleOptionSpinBox, QWidget

from .widgets import CENTER, ElidedLabel, SpiritPillButton, column, draw_action_note, label, row


class _WeightSpinBox(QSpinBox):
    """Paint the step glyphs over Qt's existing button hit areas."""

    def paintEvent(self, event):
        super().paintEvent(event)
        option = QStyleOptionSpinBox()
        self.initStyleOption(option)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        for subcontrol, flag, direction in (
            (QStyle.SubControl.SC_SpinBoxUp, self.StepEnabledFlag.StepUpEnabled, -1),
            (QStyle.SubControl.SC_SpinBoxDown, self.StepEnabledFlag.StepDownEnabled, 1),
        ):
            area = self.style().subControlRect(QStyle.ComplexControl.CC_SpinBox, option, subcontrol, self)
            center = QRectF(area).center()
            ink = self.palette().text().color()
            if not option.stepEnabled & flag:
                ink.setAlphaF(.55)
            painter.setPen(QPen(ink, 1.35, Qt.PenStyle.SolidLine,
                                Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            painter.drawPolyline(QPolygonF([
                center + QPointF(-2.75, -direction),
                center + QPointF(0, direction * 1.45),
                center + QPointF(2.75, -direction),
            ]))
        painter.end()


class _WeightInput(QWidget):
    def __init__(self, name, accessible_name, on_change, on_release):
        super().__init__()
        controls = row(self, 7)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 100)
        self.slider.setMinimumWidth(38)
        self.slider.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.slider.setObjectName(f"{name}_slider")
        self.slider.setAccessibleName(accessible_name)
        self.spin = _WeightSpinBox()
        self.spin.setRange(0, 100)
        self.spin.setFixedWidth(55)
        self.spin.setFixedHeight(25)
        self.spin.setKeyboardTracking(False)
        self.spin.setObjectName(f"{name}_spin")
        self.spin.setAccessibleName(accessible_name)
        controls.addWidget(self.slider, 1)
        controls.addWidget(self.spin)

        def slider_changed(value):
            with QSignalBlocker(self.spin):
                self.spin.setValue(value)
            on_change(value, self.slider.isSliderDown())

        self.slider.valueChanged.connect(slider_changed)
        self.slider.sliderReleased.connect(on_release)
        self.spin.valueChanged.connect(lambda value: on_change(value, False))

    def set_value(self, value):
        with QSignalBlocker(self.slider), QSignalBlocker(self.spin):
            if self.slider.value() != value:
                self.slider.setValue(value)
            if self.spin.value() != value:
                self.spin.setValue(value)


class _DistributionBar(QWidget):
    formHovered = Signal(str)

    def __init__(self):
        super().__init__()
        self.setObjectName("tuningFormDistribution")
        self.setFixedHeight(10)
        self.setMouseTracking(True)
        self._segments = ()
        self._hovered = None

    def set_distribution(self, segments):
        self._segments = tuple(segments)
        self.setAccessibleName(" · ".join(f"{name} {percent}%" for _, name, _, percent, _ in self._segments))
        self.update()

    def highlight(self, key):
        if key != self._hovered:
            self._hovered = key
            self.update()

    def _regions(self):
        total = sum(weight for _, _, weight, _, _ in self._segments)
        left = 0
        for key, name, weight, percent, tint in self._segments:
            if total and weight:
                width = self.width() * weight / total
                yield key, name, percent, tint, QRectF(left, 0, width, self.height())
                left += width

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(self.rect()), 5, 5)
        painter.setClipPath(clip)
        for key, _name, _percent, tint, bounds in self._regions():
            painter.fillRect(bounds, QColor(tint))
            if self._hovered == key:
                painter.fillRect(QRectF(bounds.x(), bounds.y(), bounds.width(), 2), QColor(255, 255, 255, 190))
        painter.end()

    def mouseMoveEvent(self, event):
        for key, name, percent, _tint, bounds in self._regions():
            if bounds.contains(event.position()):
                tooltip = f"{name} · {percent}%"
                if tooltip != self.toolTip():
                    self.setToolTip(tooltip)
                self.formHovered.emit(key)
                break

    def leaveEvent(self, event):
        self.formHovered.emit("")
        super().leaveEvent(event)


class _FormRow(QFrame):
    formHovered = Signal(str)

    def __init__(self, page, key, name, tint):
        super().__init__()
        self.key, self.display_name = key, name
        self.setObjectName(f"tuningForm_{key}")
        self.setProperty("tuningFormRow", True)
        self.setMinimumHeight(max(38, self.fontMetrics().height() + 18))
        contents = row(self, 8)
        contents.setContentsMargins(4, 0, 2, 0)
        title = QWidget()
        presentation = row(title, 7)
        self.dot = _ColorDot(tint, 10)
        presentation.addWidget(self.dot)
        presentation.addWidget(label(name), 1)
        title.setMinimumWidth(122)
        title.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        contents.addWidget(title)
        self.weight = _WeightInput(f"tuningForm_{key}", f"{name}轮换权重",
                                   page.bind_target(page.change_form, key), page.bind_target(page.submit_pending))
        contents.addWidget(self.weight, 1)
        self.percent = label("", "caption")
        self.percent.setObjectName(f"tuningForm_{key}_percent")
        self.percent.setFixedWidth(66)
        self.percent.setAlignment(CENTER)
        contents.addWidget(self.percent)
        self.reset = page.small_button("restore", page.bind_target(page.change_form, key, None, False),
                                       f"tuningForm_{key}_reset", f"重置{name}轮换权重")
        policy = self.reset.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.reset.setSizePolicy(policy)
        contents.addWidget(self.reset)
        self.set_tint(tint)

    def set_tint(self, tint):
        self.tint = tint
        self.dot.set_tint(tint)
        self.weight.slider.setStyleSheet(
            f"QSlider::sub-page:horizontal, QSlider::handle:horizontal {{ background: {tint}; }}"
        )

    def sync(self, value, percentage, modified):
        self.weight.set_value(value)
        self.percent.setText(f"{percentage}%" if value else "0% 仅手动")
        style = f"color: {self.tint}; font-weight: 600;" if value else ""
        if self.percent.styleSheet() != style:
            self.percent.setStyleSheet(style)
        self.reset.setVisible(modified)

    def enterEvent(self, event):
        self.formHovered.emit(self.key)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.formHovered.emit("")
        super().leaveEvent(event)


class _ColorDot(QWidget):
    def __init__(self, tint, size=7):
        super().__init__()
        self._tint = tint
        self.setFixedSize(size, size)

    def set_tint(self, tint):
        if tint != self._tint:
            self._tint = tint
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(self._tint))
        painter.drawEllipse(QRectF(self.rect()))
        painter.end()


class _AudioButton(SpiritPillButton):
    def __init__(self, page, entry):
        super().__init__("", page.bind_target(page.toggle_audio, entry), name=f"tuningAction_{entry.ids[0]}_audio",
                         checked=False, role="quiet")
        self.setFixedSize(28, 28)
        self._sound_enabled = True
        self._theme = page.theme

    def sync(self, entry, muted_ids, global_sound, theme):
        muted = all(key in muted_ids for key in entry.audio_ids)
        self._sound_enabled = global_sound
        self._theme = theme
        self.setChecked(muted)
        state = "已单独静音 · 点击恢复" if muted else "专属音效已开启 · 点击静音"
        if not global_sound and not muted:
            state = "全局声音已关闭 · 点击预设静音"
        self.setAccessibleName(f"{entry.label}音效")
        self.setAccessibleDescription(state)
        self.setToolTip(state)
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        draw_action_note(painter, QRectF(self.rect()), self._theme, muted=self.isChecked(),
                         sound_enabled=self._sound_enabled)
        painter.end()


_ROLE_LABELS = {
    "interaction": "互动",
    "move": "移动",
    "burst": "疾行",
    "idle": "待机",
    "flight": "起落",
    "transition": "换形",
    "gaze": "注视",
    "manual": "手动",
    "transformation": "换形",
}


class _MatrixLine(QFrame):
    def __init__(self, columns, show_form, *, header=False):
        super().__init__()
        self.columns = columns
        self.setProperty("tuningMatrixHeader" if header else "tuningMatrixRow", True)
        if header:
            self.setMinimumHeight(max(26, self.fontMetrics().height() + 8))
        else:
            self.setMinimumHeight(max(40, self.fontMetrics().height() * 2 + 8))
        contents = row(self, 6)
        contents.setContentsMargins(5, 0, 5, 0)
        minimums = (115 if show_form else 148, 59, 34, 100, 53, 54)
        stretch = (4, 2, 0, 5, 0, 0)
        for widget, width, ratio in zip(columns, minimums, stretch, strict=True):
            if ratio:
                widget.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                widget.setMinimumWidth(width)
            else:
                widget.setFixedWidth(width)
            contents.addWidget(widget, ratio)
        columns[1].setVisible(show_form)


def _centered(widget):
    cell = QWidget()
    row(cell, 0).addWidget(widget, 0, CENTER)
    return cell


class _ActionRow(_MatrixLine):
    def __init__(self, page, entry):
        self.entry = entry
        key = entry.ids[0]
        name = QWidget()
        name_layout = column(name, gap=1)
        name_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        title = ElidedLabel(entry.label, "")
        subtitle = label(_ROLE_LABELS.get(entry.role, "动作"), "caption")
        name_layout.addWidget(title)
        name_layout.addWidget(subtitle)
        title.setToolTip(" / ".join(entry.ids))
        name.setAccessibleName(entry.label)
        name.setToolTip(" / ".join(entry.ids))

        owner = QWidget()
        owner_line = row(owner, 5)
        form_name = page.form_names.get(entry.form, "通用")
        self.form_dot = _ColorDot(page.form_colors.get(entry.form, page.theme.accent))
        owner_line.addWidget(self.form_dot)
        owner_line.addWidget(ElidedLabel(form_name, "caption"), 1)

        self.audio = _AudioButton(page, entry) if entry.audio_ids else None
        audio_cell = _centered(self.audio or label("—", "caption"))

        if entry.bucket is not None and not entry.fixed_label:
            self.weight = _WeightInput(f"tuningAction_{key}", f"{entry.label}触发权重",
                                       page.bind_target(page.change_weight, entry),
                                       page.bind_target(page.submit_pending))
            weight = self.weight
        else:
            self.weight = None
            weight = QWidget()
            badge = label(entry.fixed_label or "仅手动", "tag")
            badge.setProperty("tuningWeightStatus", True)
            badge.setFixedHeight(22)
            row(weight, 0).addWidget(badge, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.percent = label("", "caption")
        self.percent.setAlignment(CENTER)
        self.percent.setObjectName(f"tuningAction_{key}_percent")

        operations = QWidget()
        actions = row(operations, 2)
        actions.setAlignment(CENTER)
        self.preview = page.small_button("actions", page.bind_target(page.preview, entry),
                                         f"tuningAction_{key}_preview", f"试播{entry.label}")
        self.reset = page.small_button("restore", page.bind_target(page.reset_action, entry),
                                       f"tuningAction_{key}_reset", f"恢复{entry.label}默认")
        policy = self.reset.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.reset.setSizePolicy(policy)
        actions.addWidget(self.preview)
        actions.addWidget(self.reset)

        super().__init__((name, owner, audio_cell, weight, self.percent, operations),
                         len(page.form_names) > 1)
        self.setObjectName(f"tuningAction_{key}")
        self.setProperty("form", entry.form)
        self.setProperty("actionIds", list(entry.ids))
        self.modified = False

    def sync(self, weights, overrides, mass, percentage, active, global_sound, theme):
        entry = self.entry
        self.modified = any(key in overrides.action_weights or key in overrides.muted_actions
                            for key in entry.ids)
        weight_values = tuple(weights[key] for key in entry.ids if key in weights)
        if self.weight is not None:
            weight = weight_values[0] if weight_values else 0
            self.weight.set_value(weight)
            if any(value != weight for value in weight_values):
                detail = " · ".join(f"{key} {weights[key]}" for key in entry.ids)
                self.weight.setToolTip(f"当前配置含不同方向权重 · {detail} · 编辑时联动")
            else:
                self.weight.setToolTip("权重为 0 时仅手动触发")
        if mass:
            self.percent.setText(f"{percentage}%")
        elif self.weight is not None:
            self.percent.setText("已暂停" if any(weight_values) else "仅手动")
        else:
            self.percent.setText("—")
        if entry.bucket is not None:
            self.percent.setToolTip(
                f"同形态、同调度池的可用权重占比 · {percentage}%\n"
                "实际触发受方向、空间与冷却约束"
            )
        self.preview.setEnabled(active)
        preview_hint = "试播桌面灵伴的左向动作" if len(entry.ids) > 1 else "在桌面灵伴上试播"
        self.preview.setToolTip(preview_hint if active else "使用此灵伴后可在桌面试播")
        self.reset.setVisible(self.modified)
        if self.audio is not None:
            audio_state = (all(key in overrides.muted_actions for key in entry.audio_ids), global_sound, theme)
            if audio_state != getattr(self, "_audio_state", None):
                self._audio_state = audio_state
                self.audio.sync(entry, overrides.muted_actions, global_sound, theme)
