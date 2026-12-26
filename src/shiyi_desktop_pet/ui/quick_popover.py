"""The persistent, body-anchored quick controls opened by a right press."""

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QRectF, QSize, Qt, Signal, QTimer
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QAbstractButton, QAbstractSlider, QAbstractSpinBox, QApplication, QComboBox, QGridLayout,
    QLayout, QLineEdit, QPlainTextEdit, QScrollArea, QScrollBar, QScroller, QSizePolicy, QTextEdit,
    QWidget,
)

from ..menu_controller import SHOWCASE_DESCRIPTION, MenuCommand
from ..models import ActionRole
from ..resource_monitor import ProcessResourceSampler, format_compact_summary
from .icons import icon
from .placement import place_popover_near_pet, work_area_for
from .state import FORM_SWITCH_MODES, SCALE_MAX, SCALE_MIN, SCALES
from .theme import reduced_motion, stylesheet
from .widgets import (
    ElidedLabel, FlowLayout, GlassPanel, PetChoiceButton, Portrait, ScaleControl, SegmentedPill,
    SpiritPillButton, WhisperBar, column, draw_action_note, label, row, rule,
)


class BurstAudioButton(SpiritPillButton):
    def __init__(self, theme, callback):
        super().__init__("疾行音", callback, name="burst_audio", role="burstAudio", theme=theme,
                         detail="同时切换当前形态向左和向右的疾行音效，适用于当前角色的所有实例。")
        fm = self.fontMetrics()
        self.setMinimumSize(max(64, fm.horizontalAdvance("疾行音") + 32), max(24, fm.height() + 6))
        self.set_audio_state(muted=False, sound_enabled=True)

    def set_audio_state(self, *, muted, sound_enabled):
        if muted:
            self.hint = "疾行音已静音（点击恢复音效）"
        elif sound_enabled:
            self.hint = "疾行音已开启（点击静音）"
        else:
            self.hint = "全局声音已关（点顶栏恢复）· 疾行音预设为开启"
        self.setAccessibleName(self.hint)
        self.setToolTip(self.hint)
        unchanged = (muted, sound_enabled) == (self._audio_muted, self._sound_enabled)
        super().set_audio_state(muted=muted, sound_enabled=sound_enabled)
        if not unchanged and (self.underMouse() or self.hasFocus()):
            self._emit_hint()

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        draw_action_note(painter, QRectF(self.width()-24, 0, 22, self.height()), self.theme,
                         muted=self._audio_muted, sound_enabled=self._sound_enabled)


class _PrimaryActionLayout(QLayout):
    """Keep the main actions in one row whenever their controls fit."""

    def __init__(self):
        super().__init__()
        self._items = []
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(4)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        return self._items[index] if 0 <= index < self.count() else None

    def takeAt(self, index):
        return self._items.pop(index) if 0 <= index < self.count() else None

    def _row_width(self, items):
        return sum(item.minimumSize().width() for item in items) + max(0, len(items) - 1) * self.spacing()

    def _rows(self, width):
        if width >= self._row_width(self._items):
            return [self._items]
        return [items for items in (self._items[:2], self._items[2:]) if items]

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._arrange(QRect(0, 0, width, 0), apply=False)

    def sizeHint(self):
        width = self._row_width(self._items)
        return QSize(width, self.heightForWidth(width))

    def minimumSize(self):
        width = max(self._row_width(self._items[:2]), self._row_width(self._items[2:]))
        return QSize(width, self.sizeHint().height())

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._arrange(rect, apply=True)

    def _arrange(self, rect, *, apply):
        y = rect.y()
        gap = self.spacing()
        for items in self._rows(rect.width()):
            if not items:
                continue
            height = max(item.sizeHint().height() for item in items)
            extra = max(0, rect.width() - self._row_width(items))
            x = rect.x()
            for i, item in enumerate(items):
                width = item.minimumSize().width() + extra // len(items) + (i < extra % len(items))
                if apply:
                    item.setGeometry(QRect(x, y, width, height))
                x += width + gap
            y += height + gap
        return max(0, y - rect.y() - gap)


class PetQuickPopover(GlassPanel):
    dismissed = Signal()
    preferred_width = 338
    _NON_DRAG_WIDGETS = (
        QAbstractButton,
        QAbstractSlider,
        QAbstractSpinBox,
        QComboBox,
        QLineEdit,
        QPlainTextEdit,
        QScrollBar,
        QTextEdit,
    )

    def __init__(self, manager, state, *, tuning=None):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint)
        self.manager = manager
        self.state = state
        self.tuning = tuning
        self._audio_pills = []
        self._burst_audio = None
        self._burst_ids = ()
        self._sound_button = None
        self._resource_button = None
        self._scale_control = None
        self._toggle_buttons = {}
        self._speak_button = None
        self._chat_button = None
        self._form_mode_button = None
        self._music_status_label = None
        self._music_toggle_btn = None
        self._music_mode_btns = {}
        self._struct_sig = None
        self._resource_sampler = manager.shared_resource_sampler()
        self._resource_timer = manager._resource_timer
        self._resource_text = "CPU — · 内存 — · 显存 —"
        self._pet_cards = {}
        self._portrait = None
        self._sound_flash = QTimer(self)
        self._sound_flash.setSingleShot(True)
        self._sound_flash.setInterval(180)
        self._sound_flash.timeout.connect(self._clear_sound_flash)
        self._tuning_connections = []
        if tuning is not None:
            self._tuning_connections = [
                tuning.petOverridesChanged.connect(self._overrides_changed),
                tuning.settingsChanged.connect(self._sync_audio),
            ]
        self.setObjectName("quickPopover")
        self.setWindowTitle("灵犀浮窗")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._expanded_actions = False
        self._all_forms = False
        self._pet = None
        self._first_release = False
        self._point = QPoint()
        self._body = QRect()
        self._rebuilding = False
        self._refresh_pending = False
        self._pending_body = None
        self._user_moved = False
        self._manual_pos: QPoint | None = None
        self._drag_press_global: QPoint | None = None
        self._drag_origin: QPoint | None = None
        self._dragging = False
        self._last_hint = ("灵犀低语", "指向控件可查看作用与参数。")
        self._layout = column(self, self.shadow_margin + 12, 5)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        if not reduced_motion():
            QScroller.grabGesture(self.scroll.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        self._layout.addWidget(self.scroll, 1)
        self._rule = rule()
        self._layout.addWidget(self._rule)
        self.whisper = None

    def open_at(self, body: QRect, point: QPoint):
        self._clear_drag()
        self._user_moved = False
        self._manual_pos = None
        self._body, self._point = QRect(body), QPoint(point)
        self._first_release = True
        self.refresh()
        self.scroll.verticalScrollBar().setValue(0)
        QApplication.instance().installEventFilter(self)
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.FocusReason.PopupFocusReason)

    def reanchor(self, body):
        if self._rebuilding:
            self._pending_body = QRect(body)
            return
        self._set_anchor(body)
        if not self._user_moved:
            self._resize_to_contents()

    def _clear_drag(self):
        self._drag_press_global = None
        self._drag_origin = None
        if self._dragging:
            self._dragging = False
            self.unsetCursor()

    def _is_draggable_target(self, widget: QWidget) -> bool:
        current: QWidget | None = widget
        while current is not None and current is not self:
            if isinstance(current, self._NON_DRAG_WIDGETS) and current.isEnabled():
                return False
            current = current.parentWidget()
        return True

    @staticmethod
    def _clamp_manual_rect(
        pos: QPoint, size: QSize, areas: list[QRect], *, cursor: QPoint | None = None,
    ) -> QRect:
        anchor_point = cursor if cursor is not None else pos + QPoint(size.width() // 2, min(16, size.height() // 2))
        screen = work_area_for(QRect(pos, size), anchor_point, areas)
        margin = min(6, (screen.width() - 1) // 2, (screen.height() - 1) // 2)
        work = screen.adjusted(margin, margin, -margin, -margin)
        width = min(work.width(), size.width())
        height = min(work.height(), size.height())
        x = max(work.left(), min(pos.x(), work.right() - width + 1))
        y = max(work.top(), min(pos.y(), work.bottom() - height + 1))
        return QRect(x, y, width, height)

    def _set_anchor(self, body):
        offset = self._point - self._body.topLeft()
        x = min(1., max(0., offset.x() / max(1, self._body.width())))
        y = min(1., max(0., offset.y() / max(1, self._body.height())))
        self._body = QRect(body)
        self._point = body.topLeft() + QPoint(round(x*body.width()), round(y*body.height()))

    def _button(self, text, command=None, *, callback=None, scope="", **kwargs):
        if callback is None:
            callback = lambda: self.run(command)
        if command is not None:
            key = command.value if command.kind == "action" else command.target or command.value
            full = self._descriptions.get((command.kind, key))
            if full:
                detail = kwargs.get("detail", "") if command.kind == "action" else ""
                kwargs["detail"] = (detail + "\n" + full).strip()
        if scope:
            kwargs["detail"] = (kwargs.get("detail", "") + "\n" + scope).strip()
        def activate():
            self._disarm_quit()
            callback()

        return SpiritPillButton(text, activate, theme=self.theme, **kwargs)

    def run(self, command):
        self.manager.run(command, instance_id=self.state.instance_id)

    def open_hub(self, page=None):
        self.manager.open_hub(page, instance_id=self.state.instance_id)

    def _toggle(self, text, key, **kwargs):
        enabled = getattr(self.state.settings, key)
        initial = self.state.toggle_command(key)
        full = self._descriptions.get((initial.kind, initial.target or initial.value))
        if full:
            kwargs["detail"] = (kwargs.get("detail", "") + "\n" + full).strip()
        btn = self._button(text, callback=lambda k=key: self.run(self.state.toggle_command(k)),
                           checked=enabled, **kwargs)
        self._toggle_buttons[key] = btn
        return btn

    def refresh_previews(self, pet_ids=None):
        for pet_id in self._pet_cards if pet_ids is None else pet_ids:
            card = self._pet_cards.get(pet_id)
            if card is not None:
                card.set_preview(self.state.preview(pet_id))
        if self._portrait is not None and (pet_ids is None or self._pet in pet_ids):
            self._portrait.set_preview(self.state.preview(self._pet))

    def _compute_struct_sig(self, theme):
        s = self.state
        cfg = s.settings
        owner = cfg.wallpaper_owner_instance_id or s.app.instance_router.primary_instance_id
        return (
            theme,
            s.instance_id,
            s.pet_id,
            s.form,
            id(s.catalog),
            id(s.snapshot),
            tuple((p.instance_id, p.pet_id) for p in s.app.instances.values()),
            s.has_voice,
            s.has_music,
            s.has_form_music,
            s.can_import_music,
            len(s.form_music_tracks),
            cfg.wallpaper_sync_enabled,
            owner == s.instance_id if cfg.wallpaper_sync_enabled else None,
            s.has_multiple_forms and s.instance.multiform.exit_requested,
            self._expanded_actions,
            self._all_forms,
            s.wander_reason,
            s.gaze_here,
            cfg.menu_details_enabled,
            cfg.ai_enabled,
        )

    def _sync_in_place(self):
        s = self.state
        cfg = s.settings
        for key, btn in self._toggle_buttons.items():
            checked = getattr(cfg, key)
            btn.setChecked(checked)
            if key == "auto_form_switch_enabled":
                btn.setText("自动" if checked else "锁定")
                btn.setIcon(icon("unlock" if checked else "lock", self.theme.accent))
                btn.hint = "锁定当前形态" if checked else "允许自动切换形态"
        if self._speak_button is not None:
            self._speak_button.setEnabled(cfg.voice_enabled or cfg.voice_subtitles_enabled)
        if self._form_mode_button is not None:
            mode = cfg.form_switch_mode
            next_mode = "instant" if mode == "transition" else "transition"
            labels = dict(FORM_SWITCH_MODES)
            self._form_mode_button.setText(labels[mode])
            self._form_mode_button.setChecked(mode == "transition")
            self._form_mode_button.hint = f"改用{labels[next_mode]}"
        if self._scale_control is not None:
            self._scale_control.sync_value(cfg.scale_percent)
        if self._music_status_label is not None:
            track = s.current_music_track
            if s.music_playing and track is not None:
                artist = f" - {track.artist}" if track.artist else ""
                status = f"♪ 《{track.title}》{artist}"
            elif s.music_paused and track is not None:
                status = f"已暂停 · 《{track.title}》"
            else:
                status = f"内置 {len(s.form_music_tracks)} 首"
            self._music_status_label.setText(f"{s.form_music_label} · {status}")
        if self._music_toggle_btn is not None:
            track = s.current_music_track
            toggle_label = "暂停" if s.music_playing else ("继续" if (s.music_paused and track is not None) else "播放")
            self._music_toggle_btn.setText(toggle_label)
            self._music_toggle_btn.setChecked(s.music_playing)
            self._music_toggle_btn.hint = f"{toggle_label}内置背景音乐"
        for mode_key, btn in self._music_mode_btns.items():
            btn.setChecked(s.form_music_mode == mode_key)
        self._sync_audio()
        self._sync_resource_hud_state()

    def refresh(self, *, force=False):
        if self._rebuilding:
            self._refresh_pending = True
            return
        theme = self.state.theme()
        if self.scroll.widget() is not None and self.whisper is not None:
            signature = self._compute_struct_sig(theme)
            dragging = self._scale_control is not None and self._scale_control.preview_active
            same_target = self._scale_target == (self.state.instance_id, self.state.pet_id, self.state.form)
            # Keep the pointer grab, including when the preview changes the
            # sampled accent. An explicit theme switch can restyle a released
            # slider even if its down flag outlived the mouse grab.
            restyle = (self._theme_mode != self.state.settings.ui_theme
                       and self._scale_control.slider.isSliderDown()
                       and not QApplication.mouseButtons() & Qt.MouseButton.LeftButton)
            defer = dragging and same_target and not restyle
            if defer or (not force and signature == self._struct_sig):
                self._refresh_pending = defer and signature != self._struct_sig
                self.refresh_previews()
                self._sync_in_place()
                return
        self._refresh_pending = False
        self._rebuilding = True
        try:
            self._rebuild_contents(theme)
        finally:
            self._rebuilding = False
            if self._refresh_pending:
                QTimer.singleShot(0, self, self._finish_refresh)
        body, self._pending_body = self._pending_body, None
        if body is not None:
            self.reanchor(body)

    def _finish_refresh(self):
        if self._refresh_pending and self.isVisible():
            self.refresh()

    def _rebuild_contents(self, theme):
        state = self.state
        focus = self.focusWidget()
        focus_name = focus.objectName() if focus else ""
        previous_scroll = self.scroll.verticalScrollBar().value()
        scale = self._scale_control
        target = (state.instance_id, state.pet_id, state.form)
        if scale is not None and self._scale_target != target:
            # Cancelling a preview can synchronously reanchor the popover.
            scale.retire()
            self._scale_control = None
        self._descriptions = state.command_help()
        if self._pet != state.pet_id:
            self._pet, self._expanded_actions = state.pet_id, False
            self._all_forms = False
            self._last_hint = ("灵犀低语", "指向控件可查看作用与参数。")
        self._theme_mode = state.settings.ui_theme
        built_sig = self._compute_struct_sig(theme)
        if theme != getattr(self, "theme", None):
            self.set_theme(theme)
            self.setStyleSheet(stylesheet(theme) + f"""
                QPushButton {{ padding: 3px 5px; }}
                QPushButton[role="segment"] {{ padding: 3px 4px; }}
                QPushButton[actionPill="true"] {{ border-radius: 7px; }}
                QPushButton[role="quiet"] {{ padding: 3px; }}
                QPushButton[role="subtle"] {{ color: {theme.muted}; background: {theme.elevated}; }}
                QPushButton[role="subtle"]:hover,
                QPushButton[role="subtle"]:checked {{ color: {theme.accent}; background: {theme.tint}; }}
                QLabel[role="heading"] {{ font-size: 16px; }}
                QLabel#formBadge {{ padding: 1px 5px; }}
            """)
        content = QWidget()
        layout = column(content, 0, 5)
        self._pet_cards.clear()
        self._audio_pills.clear()
        self._burst_audio = None
        self._burst_ids = ()
        self._sound_button = None
        self._resource_button = None
        self._toggle_buttons.clear()
        self._speak_button = None
        self._chat_button = None
        self._form_mode_button = None
        self._music_status_label = None
        self._music_toggle_btn = None
        self._music_mode_btns.clear()
        self._header(layout)
        if state.has_voice:
            self._primary_actions(layout)
        self._forms(layout)
        self._form_music(layout)
        self._actions(layout)
        self._controls(layout)
        self._pets(layout)
        if self.whisper is not None:
            self.whisper.quit_button.disarm()
            self._layout.removeWidget(self.whisper)
            self.whisper.hide()
            self.whisper.deleteLater()
        self.whisper = WhisperBar(theme, state.settings.menu_details_enabled,
                                  self._toggle_details, pet_name=state.catalog.display_name,
                                  quit_app=lambda: self.run(MenuCommand("quit")))
        self.whisper.quit_button.hinted.connect(self._hint)
        self.whisper.set_hint(*self._last_hint)
        if self.whisper.expanded:
            self.whisper.technical.setMinimumHeight(self.fontMetrics().lineSpacing()*2)
        self._layout.addWidget(self.whisper)
        self.whisper.show()
        previous = self.scroll.takeWidget()
        if previous:
            previous.hide()
            previous.deleteLater()
        self.scroll.setWidget(content)
        self._struct_sig = built_sig
        for button in content.findChildren(SpiritPillButton):
            button.hinted.connect(self._hint)
        self._sync_audio()
        focus_target = None
        if focus_name:
            current = self.whisper.findChild(QWidget, focus_name) or content.findChild(QWidget, focus_name)
            if (current is not None and current.isVisibleTo(self) and current.isEnabled()
                    and current.focusPolicy() != Qt.FocusPolicy.NoFocus):
                current.setFocus(Qt.FocusReason.OtherFocusReason)
                focus_target = current
        body, self._pending_body = self._pending_body, None
        if body is not None:
            self._set_anchor(body)
        self._resize_to_contents()
        self.scroll.verticalScrollBar().setValue(previous_scroll)
        if focus_target is not None and content.isAncestorOf(focus_target):
            self.scroll.ensureWidgetVisible(focus_target, 6, 6)

    def _toggle_details(self):
        self._disarm_quit()
        self.run(self.state.toggle_command("menu_details_enabled"))

    def _disarm_quit(self):
        if self.whisper is not None:
            self.whisper.quit_button.disarm()

    def _hint(self, summary, detail):
        self._last_hint = summary, detail
        if self.whisper is None:
            return
        height = self.whisper.details_area.height()
        self.whisper.set_hint(summary, detail)
        if self.whisper.expanded and not self._rebuilding and self.whisper.details_area.height() != height:
            self._resize_to_contents()

    def set_status(self, message, *, tone="info"):
        if self.whisper is None:
            return
        if message:
            self.whisper.set_hint(message, message)
        else:
            self.whisper.set_hint(*self._last_hint)

    def _resize_to_contents(self):
        content = self.scroll.widget()
        if content is None or content.layout() is None or self.whisper is None:
            return
        areas = [s.availableGeometry() for s in QApplication.screens()]
        if not areas:
            return
        area = work_area_for(self._body, self._point, areas)
        content.ensurePolished()
        self.scroll.ensurePolished()
        body_layout = content.layout()
        body_layout.setContentsMargins(0, 0, 0, 0)
        margins = self._layout.contentsMargins()
        sides = margins.left() + margins.right()
        borders = margins.top() + margins.bottom() + self._rule.height()
        normal_gap, compact_gap = 5, 3
        scrollbar = self.scroll.verticalScrollBar().sizeHint().width()
        scroll_gutter = max(scrollbar, 5) + 4
        min_width = sides + max(body_layout.minimumSize().width() + scrollbar,
                                self.whisper.minimumSizeHint().width())

        def non_scroll_height(compact, width):
            gap = compact_gap if compact else normal_gap
            return borders + 2*gap + self.whisper.preferred_height(compact=compact, width=max(1, width - sides))

        min_height = non_scroll_height(True, min_width) + self.scroll.minimumSizeHint().height()

        def natural_height(width, *, compact=False, scrolling=False, gutter=False):
            extra = scroll_gutter if (scrolling and gutter) else (scrollbar if scrolling else 0)
            viewport = max(1, width - sides - extra)
            content_height = body_layout.heightForWidth(viewport)
            if content_height < 0:
                content_height = content.sizeHint().height()
            return non_scroll_height(compact, width) + content_height

        if self._user_moved and self._manual_pos is not None:
            area = work_area_for(
                QRect(self._manual_pos, self.size()),
                self._manual_pos + QPoint(max(1, self.width()) // 2, 16),
                areas,
            )
            margin = min(6, (area.width() - 1) // 2, (area.height() - 1) // 2)
            max_width = max(1, area.width() - 2 * margin)
            max_height = max(min_height, area.height() - 2 * margin)
            width = min(max_width, max(self.preferred_width, min_width))
            compact = max_height < natural_height(width)
            scrolling = max_height < natural_height(width, compact=compact)
            use_gutter = False
            if scrolling and width + scroll_gutter <= max_width:
                width = max(width, self.preferred_width + scroll_gutter)
                use_gutter = True
            body_layout.setContentsMargins(0, 0, 4 if use_gutter else 0, 0)
            height = min(max_height, natural_height(width, compact=compact, scrolling=scrolling, gutter=use_gutter))
            self._layout.setSpacing(compact_gap if compact else normal_gap)
            self.whisper.set_compact(compact, width=max(1, width - sides))
            rect = self._clamp_manual_rect(self._manual_pos, QSize(width, height), areas)
            self._manual_pos = rect.topLeft()
            self.setGeometry(rect)
            return

        width = min(area.width(), max(self.preferred_width, min_width))
        rect = place_popover_near_pet(self._body, self._point, QSize(width, natural_height(width)), areas,
                                      minimum_size=QSize(min_width, min_height))
        # A side slot can narrow the panel. Reflow at its viewport width before
        # testing the remaining height with the compact footer and scrollbar.
        width = rect.width()
        compact = rect.height() < natural_height(width)
        scrolling = rect.height() < natural_height(width, compact=compact)
        use_gutter = False
        if scrolling and width >= self.preferred_width:
            widened = min(area.width(), max(width, self.preferred_width + scroll_gutter, min_width + 4))
            probe = place_popover_near_pet(self._body, self._point, QSize(widened, rect.height()), areas,
                                           minimum_size=QSize(min_width, min_height))
            if probe.width() >= widened:
                width = widened
                use_gutter = True
        body_layout.setContentsMargins(0, 0, 4 if use_gutter else 0, 0)
        height = natural_height(width, compact=compact, scrolling=scrolling, gutter=use_gutter)
        self._layout.setSpacing(compact_gap if compact else normal_gap)
        self.whisper.set_compact(compact, width=max(1, width - sides))
        rect = place_popover_near_pet(self._body, self._point, QSize(width, height), areas,
                                      minimum_size=QSize(min(width, area.width()), min_height))
        self.setGeometry(rect)

    def _header(self, layout):
        s, t = self.state, self.theme
        top = row(gap=4)
        layout.addLayout(top)
        portrait = Portrait(s.preview(s.pet_id), s.catalog.display_name, t, 40)
        self._portrait = portrait
        portrait.setCursor(Qt.CursorShape.OpenHandCursor)
        top.addWidget(portrait)
        identity = column(gap=2)
        title = ElidedLabel(s.catalog.display_name, "heading")
        title.setCursor(Qt.CursorShape.OpenHandCursor)
        identity.addWidget(title)
        badge = ElidedLabel(s.form_label, "tag")
        badge.setObjectName("formBadge")
        badge.setCursor(Qt.CursorShape.OpenHandCursor)
        identity.addWidget(badge, 0, Qt.AlignmentFlag.AlignLeft)
        top.addLayout(identity, 1)
        tools = []
        if s.catalog.has_audio:
            self._sound_button = self._toggle("", "sound_enabled", name="sound", role="quiet",
                                              symbol="volume" if s.settings.sound_enabled else "mute",
                                              hint="切换全局动作音效", scope="适用于全部灵伴的动作音效。")
            tools.append(self._sound_button)
        tools.extend((
            self._toggle("", "always_on_top", name="pin", role="quiet", symbol="pin",
                         hint="切换始终置顶", scope="仅改变当前桌面实例的置顶状态。"),
            self._button("", MenuCommand("center"), name="center", role="quiet", symbol="center",
                         hint="回到屏幕中央", scope="仅移动当前桌面实例。"),
            self._button("主控台", callback=self.open_hub, name="hub", role="quiet", symbol="hub",
                         hint="打开灵伴主控台", detail="浏览灵伴、选择动作和调整行为。"),
        ))
        for b in tools:
            if b.objectName() == "hub":
                min_w = max(62, b.fontMetrics().horizontalAdvance(b.text()) + 24)
                b.setMinimumSize(min_w, 27)
                b.setFixedHeight(27)
            else:
                b.setFixedSize(23, 27)
            b.setAccessibleName(b.hint)
            top.addWidget(b)
        if s.has_multiple_forms and s.instance.multiform.exit_requested:
            layout.addWidget(label("正在退出当前形态…", "caption"))
        if s.settings.wallpaper_sync_enabled:
            owner = s.settings.wallpaper_owner_instance_id or s.app.instance_router.primary_instance_id
            owns_wallpaper = owner == s.instance_id
            control = self._button(
                "壁纸正在跟随此灵伴" if owns_wallpaper else "让壁纸跟随此灵伴",
                MenuCommand("wallpaper_owner_instance_id", s.instance_id),
                name="wallpaperOwner", checked=owns_wallpaper,
            )
            control.setEnabled(not owns_wallpaper)
            layout.addWidget(control)
        layout.addWidget(rule())

    def _forms(self, layout):
        s = self.state
        if not s.has_multiple_forms:
            return
        section = QWidget()
        section.setObjectName("formsSection")
        content = column(section, gap=4)
        bar = row()
        bar.addWidget(label("形态", "caption"))
        bar.addStretch()
        auto = s.settings.auto_form_switch_enabled
        bar.addWidget(self._toggle("自动" if auto else "锁定", "auto_form_switch_enabled",
                                   symbol="unlock" if auto else "lock", name="form_lock",
                                   hint="锁定当前形态" if auto else "允许自动切换形态",
                                   detail="锁定后仍可手动切换形态。",
                                   scope="自动换形偏好适用于全部灵伴。"))
        mode = s.settings.form_switch_mode
        next_mode = "instant" if mode == "transition" else "transition"
        labels = dict(FORM_SWITCH_MODES)
        self._form_mode_button = self._button(
            labels[mode],
            callback=lambda: self.run(MenuCommand(
                "form_switch_mode",
                "instant" if self.state.settings.form_switch_mode == "transition" else "transition",
            )),
            name="form_switch_mode",
            checked=mode == "transition", hint=f"改用{labels[next_mode]}",
            detail="完整过渡播放换形动画，直接切换立即显示目标形态。",
            scope="换形方式适用于全部灵伴。",
        )
        bar.addWidget(self._form_mode_button)
        content.addLayout(bar)
        flow = FlowLayout()
        for form in s.forms:
            pill = self._button(form.label, MenuCommand("form", form.key),
                                name=s.form_control_name(form.key), checked=form.key == s.form,
                                hint=f"切换至「{form.label}」", elide=True)
            pill.setAccessibleName(form.label)
            flow.addWidget(pill)
        content.addLayout(flow)
        layout.addWidget(section)

    def _form_music(self, layout):
        s = self.state
        if not s.has_music:
            return
        section = QWidget()
        section.setObjectName("musicSection")
        content = column(section, gap=4)
        bar = row()
        track = s.current_music_track
        if s.music_playing and track is not None:
            artist = f" - {track.artist}" if track.artist else ""
            status = f"♪ 《{track.title}》{artist}"
        elif s.music_paused and track is not None:
            status = f"已暂停 · 《{track.title}》"
        else:
            status = f"内置 {len(s.form_music_tracks)} 首"
        self._music_status_label = ElidedLabel(f"{s.form_music_label} · {status}", "caption")
        bar.addWidget(self._music_status_label, 1)
        content.addLayout(bar)
        flow = FlowLayout()
        if s.has_form_music:
            action_audio_btn = self._button(
                "动作原声",
                MenuCommand("form_music_mode", "action_audio"),
                name="form_music_action_audio",
                checked=s.form_music_mode == "action_audio",
                hint="奏乐形态时播放动作自带原声，不自动切入曲库音乐",
                detail="使用动作本身的原声，关闭进入形态时的自动播放曲库。",
            )
            self._music_mode_btns["action_audio"] = action_audio_btn
            flow.addWidget(action_audio_btn)
            library_btn = self._button(
                "曲库伴奏",
                MenuCommand("form_music_mode", "music_library"),
                name="form_music_library",
                checked=s.form_music_mode == "music_library",
                hint="奏乐形态时播放曲库音乐，完整播完一首后再退出形态",
                detail="自动从曲库选曲伴奏并静音动作原声，保证整曲完整播放完毕后才自然退出形态。",
            )
            self._music_mode_btns["music_library"] = library_btn
            flow.addWidget(library_btn)
        toggle_label = "暂停" if s.music_playing else ("继续" if (s.music_paused and track is not None) else "播放")
        self._music_toggle_btn = self._button(
            toggle_label, MenuCommand("music_toggle"), name="music_toggle",
            checked=s.music_playing,
            hint=f"{toggle_label}内置背景音乐",
            detail="播放或暂停内置原声与本地导入曲目。",
        )
        flow.addWidget(self._music_toggle_btn)
        flow.addWidget(self._button(
            "换一首", MenuCommand("music_next"), name="music_next", symbol="random",
            hint="随机切换下一首曲目", detail="从内置曲库与已导入曲目中随机切歌。",
        ))
        if s.can_import_music:
            flow.addWidget(self._button(
                "导入曲目", MenuCommand("music_import"), name="music_import", symbol="folder",
                hint="导入本地音频文件（mp3/wav/ogg/flac/m4a）",
                detail="可将本地曲目永久加入曲库并立即播放。",
            ))
        if len(s.form_music_tracks) > 6:
            flow.addWidget(self._button(
                "选曲", callback=lambda: self.open_hub("actions"),
                name="music_browse", role="subtle",
                hint="在主控台浏览全部曲库并点播",
                detail="查看主题曲、原声配乐与本地导入列表。",
            ))
        content.addLayout(flow)
        layout.addWidget(section)

    def _primary_actions(self, layout):
        s = self.state
        primary = _PrimaryActionLayout()
        primary.addWidget(self._button("随机动作", s.random_command, name="random", role="primary",
                                       symbol="random", hint="让灵伴自己挑一个动作",
                                       detail="按当前形态的动作权重抽取，并遵守冷却时间。"))
        showcase = self._button("动作展示", MenuCommand("showcase"), name="showcase",
                                symbol="showcase", hint="依次播放各形态的动作")
        showcase.setToolTip(SHOWCASE_DESCRIPTION)
        primary.addWidget(showcase)
        layout.addLayout(primary)
        if s.has_voice:
            speak = self._button("说句话", MenuCommand("speak"), name="speak")
            speak.setEnabled(s.settings.voice_enabled or s.settings.voice_subtitles_enabled)
            self._speak_button = speak
            primary.addWidget(speak)
            voice = row(gap=4)
            voice.addWidget(self._toggle("角色语音", "voice_enabled", name="voice_enabled",
                                         scope="语音播放设置适用于全部灵伴。"), 1)
            voice.addWidget(self._toggle("语音字幕", "voice_subtitles_enabled",
                                         name="voice_subtitles_enabled",
                                         scope="语音字幕设置适用于全部灵伴。"), 1)
            layout.addLayout(voice)
        ai_on = s.settings.ai_enabled
        self._chat_button = self._button(
            "聊天",
            callback=lambda: self.manager.open_chat_input(s.instance_id),
            name="chat",
            role="" if ai_on else "subtle",
            hint="与当前灵伴聊天" if ai_on else "AI 对话未启用，点击前往设置",
            detail="" if ai_on else "点击打开主控台「AI 对话」页启用并配置服务。",
        )
        if not ai_on:
            self._chat_button.setToolTip("AI 对话未启用，点击前往设置")
        primary.addWidget(self._chat_button)

    def _actions(self, layout):
        s = self.state
        heading = row()
        heading.addWidget(label("互动动作", "caption"), 1)
        if s.has_multiple_forms:
            heading.addWidget(self._button("全部形态", callback=self._toggle_all_forms, role="subtle",
                                           name="all_forms", checked=self._all_forms))
        layout.addLayout(heading)
        if not s.has_voice:
            self._primary_actions(layout)
        if self._all_forms:
            for form in s.forms:
                actions = s.interactions_for(form.key)
                if not actions:
                    continue
                group = QWidget()
                group.setObjectName(f"interactions_{form.key}")
                group_layout = column(group, gap=4)
                title = row(gap=5)
                title.addWidget(ElidedLabel(form.label, "caption"))
                if form.key == s.form:
                    title.addWidget(label("当前", "tag"))
                title.addStretch()
                group_layout.addLayout(title)
                self._interaction_grid(group_layout, actions, form=form.key)
                layout.addWidget(group)
        else:
            actions = s.interactions
            self._interaction_grid(layout, actions if self._expanded_actions else actions[:6])
            if len(actions) > 6:
                layout.addWidget(self._button("收起动作" if self._expanded_actions else f"展开其余 {len(actions)-6} 项",
                                              callback=self._expand_actions, role="quiet", name="more_actions"))
        self._movement(layout)

    def _movement(self, layout):
        s = self.state
        self._burst_ids = tuple(
            action.action_id for direction in (-1, 1)
            for action in s.catalog.movement_actions_for(s.form, direction)
            if action.role == ActionRole.BURST_MOVE and action.audio_path is not None
        )
        if self.tuning is not None and self._burst_ids:
            heading = row()
            heading.addWidget(label("位移", "caption"), 1)
            self._burst_audio = BurstAudioButton(self.theme, lambda: self._toggle_audio(self._burst_ids))
            heading.addWidget(self._burst_audio)
            layout.addLayout(heading)
        movement = row(gap=3)
        movements = s.movements
        for action, text in movements:
            movement.addWidget(self._button(text, MenuCommand("action", action), name=f"move_{action}",
                                            hint=s.catalog.definition(action).label, detail=s.action_detail(action),
                                            role="subtle" if len(movements) == 1 else ""), int(len(movements) > 1))
        if len(movements) == 1:
            movement.addStretch()
        layout.addLayout(movement)

    def _interaction_grid(self, layout, actions, *, form=None):
        if not actions:
            return
        s = self.state
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        prefix = "act_" if form is None else f"act_{form}_"
        for i, action in enumerate(actions):
            d = s.catalog.definition(action)
            has_audio = d.audio_path is not None
            owner = s.catalog.form_for_action(action, s.form) if form is not None else None
            target = form if owner != form else None
            b = self._button(d.label, MenuCommand("action", action, target), name=f"{prefix}{action}",
                             badge=s.shortcut(action), audio=has_audio, elide=True,
                             audio_callback=(lambda action_id=action: self._toggle_audio((action_id,)))
                             if has_audio and self.tuning is not None else None,
                             hint=f"播放「{d.label}」", detail=s.action_detail(action),
                             scope="单独静音适用于当前角色的所有实例。" if has_audio and self.tuning else "")
            b.setAccessibleName(d.label)
            b.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            b.setFixedHeight(30)
            b.setProperty("actionPill", True)
            if has_audio:
                self._audio_pills.append((action, b))
            grid.addWidget(b, i//2, i%2, 1, 2 if len(actions) == 1 else 1)
        layout.addLayout(grid)

    def _overrides_changed(self, pet_id):
        if pet_id == self.state.pet_id:
            self._sync_audio()

    def _sync_audio(self, *_):
        if self.tuning is None or self.whisper is None:
            return
        sound_enabled = self.tuning.settings.sound_enabled
        muted = self.tuning.overrides(self.state.pet_id).muted_actions
        for action, pill in self._audio_pills:
            pill.set_audio_state(muted=action in muted, sound_enabled=sound_enabled)
        if self._burst_audio is not None:
            self._burst_audio.set_audio_state(muted=all(action in muted for action in self._burst_ids),
                                              sound_enabled=sound_enabled)
        if self._sound_button is not None:
            self._sound_button.setChecked(sound_enabled)
            self._sound_button.setIcon(icon("volume" if sound_enabled else "mute", self.theme.accent))

    def _toggle_audio(self, action_ids):
        self._disarm_quit()
        pet_id = self.state.pet_id
        muted = self.tuning.overrides(pet_id).muted_actions
        mute = not all(action in muted for action in action_ids)
        self.tuning.edit(pet_id, muted_actions=dict.fromkeys(action_ids, mute))
        if not self.tuning.settings.sound_enabled and self._sound_button is not None and not reduced_motion():
            self._sound_button.setProperty("soundFlash", True)
            self._sound_button.style().unpolish(self._sound_button)
            self._sound_button.style().polish(self._sound_button)
            self._sound_flash.start()

    def _clear_sound_flash(self):
        if self._sound_button is not None:
            self._sound_button.setProperty("soundFlash", False)
            self._sound_button.style().unpolish(self._sound_button)
            self._sound_button.style().polish(self._sound_button)

    def _expand_actions(self):
        self._expanded_actions = not self._expanded_actions
        self.refresh()

    def _toggle_all_forms(self):
        self._all_forms = not self._all_forms
        self.refresh()

    def _controls(self, layout):
        s = self.state
        layout.addWidget(rule())
        dock = row(gap=4)
        reason = s.wander_reason
        wander = self._toggle("闲逛", "wander_enabled", name="wander", symbol="wander",
                              hint=reason or "允许灵伴在桌面闲逛", detail="偏好会保留，回到可漫游形态后生效。",
                              scope="闲逛偏好适用于全部灵伴。")
        dock.addWidget(wander, 1)
        if s.any_gaze:
            gaze = self._toggle("注视" if s.gaze_here else "注视暂挂", "gaze_enabled", name="gaze",
                                symbol="gaze", hint="跟随鼠标目光" if s.gaze_here else "当前形态暂停注视",
                                scope="注视偏好适用于全部灵伴。")
            gaze.setEnabled(s.gaze_here)
            dock.addWidget(gaze, 1)
        dock.addWidget(self._toggle("自主", "autonomous_actions_enabled", name="autonomous",
                                    symbol="leaf", hint="让灵伴空闲时自己做小动作",
                                    scope="自主行为偏好适用于全部灵伴。"), 1)
        layout.addLayout(dock)
        if reason:
            layout.addWidget(label(f"闲逛 · {reason}", "caption"))
        if self._scale_control is not None:
            layout.addWidget(self._scale_control)
            self._scale_control.sync_value(s.settings.scale_percent)
            return
        scale_control = ScaleControl(
            s.settings.scale_percent,
            s.scale_label,
            lambda n: self.run(MenuCommand("scale", n)),
            on_preview=s.instance.preview_scale,
            on_cancel=s.instance.clear_scale_preview,
            instance=s.instance,
            presets=SCALES,
            minimum=SCALE_MIN,
            maximum=SCALE_MAX,
            compact=True,
            show_presets=False,
        )
        scale_scope = "灵伴大小仅影响当前桌面实例。"
        scale_control.slider.setAccessibleDescription(scale_scope)
        scale_control.spinbox.setAccessibleDescription(scale_scope)
        scale_control.hinted.connect(lambda hint, detail: self._hint(hint, f"{detail}\n{scale_scope}"))
        scale_control.previewFinished.connect(self._finish_refresh, Qt.ConnectionType.QueuedConnection)
        self._scale_target = (s.instance_id, s.pet_id, s.form)
        self._scale_control = scale_control
        layout.addWidget(scale_control)

    def _pets(self, layout):
        s = self.state
        layout.addWidget(rule())
        strip = row(gap=4)
        pets = list(s.snapshot.pets[:4])
        current = s.snapshot.by_id(s.pet_id)
        if current and current not in pets and pets:
            pets[-1] = current
        for pet in pets:
            b = PetChoiceButton(pet, s.preview(pet.pet_id), self.theme, pet.pet_id == s.pet_id,
                                lambda key=pet.pet_id: self.run(MenuCommand("pet", key)), compact=True)
            # The portrait is 25 px and the caption already elides.
            self._pet_cards[pet.pet_id] = b
            b.setMinimumWidth(34)
            strip.addWidget(b, 1)
        layout.addLayout(strip)
        desktop = row(gap=4)
        desktop.addWidget(self._button("更多灵伴", callback=lambda: self.open_hub("gallery"), name="openGallery"), 1)
        desktop.addWidget(self._button("收回桌面", MenuCommand("close_instance"), name="dismissPet"), 1)
        layout.addLayout(desktop)
        self._resource_button = self._button(
            self._resource_text,
            callback=self.manager.toggle_resource_hud,
            name="resourceMonitor",
            role="resourcePill",
            checked=self.manager.resource_hud_visible,
            hint="点击开启/关闭桌面实时资源悬浮窗",
            detail="实时显示本进程 CPU、内存、独显显存占用与合成方式，点击可固定到桌面悬浮监控。",
            elide=True,
        )
        layout.addWidget(self._resource_button)

    def _sync_resource_hud_state(self):
        if self._resource_button is not None:
            self._resource_button.setChecked(self.manager.resource_hud_visible)

    def _update_resource_summary(self, snap=None):
        if self._resource_button is None or self._rebuilding:
            return
        if snap is None:
            snap = self.manager.resource_snapshot()
        self._resource_text = format_compact_summary(snap)
        self._resource_button.setText(self._resource_text)
        self._resource_button.setChecked(self.manager.resource_hud_visible)

    def _visible_tuning_hub(self):
        hub = self.manager.hub
        if (hub is not None and hub.state.instance_id == self.state.instance_id
                and hub.page_key == "full_settings" and hub.isVisible() and not hub.isMinimized()):
            return hub
        return None

    def _finish_deactivation(self):
        if not self.isVisible() or self.manager.is_pin_focus_transfer(self):
            return
        active = QApplication.activeWindow()
        hub = self._visible_tuning_hub()
        if active is not self and (hub is None or active is not hub):
            self.close()

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind == QEvent.Type.MouseButtonRelease and self._first_release and event.button() == Qt.MouseButton.RightButton:
            self._first_release = False
            event.accept()
            return True
        if kind == QEvent.Type.MouseButtonPress and isinstance(watched, QWidget):
            self._first_release = False
            window = watched.window()
            if window is not self and window is not self._visible_tuning_hub():
                self._clear_drag()
                self.close()
            else:
                if self.whisper is not None and watched is not self.whisper.quit_button:
                    self._disarm_quit()
                if (window is self and event.button() == Qt.MouseButton.LeftButton
                        and self._is_draggable_target(watched)):
                    self._drag_press_global = event.globalPosition().toPoint()
                    self._drag_origin = self.pos()
                    self._dragging = False
        elif kind == QEvent.Type.MouseMove and self._drag_press_global is not None and self._drag_origin is not None:
            if not (event.buttons() & Qt.MouseButton.LeftButton):
                self._clear_drag()
            else:
                cursor_global = event.globalPosition().toPoint()
                delta = cursor_global - self._drag_press_global
                if not self._dragging and delta.manhattanLength() >= QApplication.startDragDistance():
                    self._dragging = True
                    self._user_moved = True
                    self.setCursor(Qt.CursorShape.ClosedHandCursor)
                if self._dragging:
                    areas = [s.availableGeometry() for s in QApplication.screens()]
                    if areas:
                        rect = self._clamp_manual_rect(
                            self._drag_origin + delta, self.size(), areas, cursor=cursor_global,
                        )
                        target = rect.topLeft()
                        self._manual_pos = target
                        if rect.size() != self.size():
                            self.setGeometry(rect)
                        else:
                            self.move(target)
                    else:
                        target = self._drag_origin + delta
                        self._manual_pos = target
                        self.move(target)
                    event.accept()
                    return True
        elif (kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton
              and self._drag_press_global is not None):
            was_dragging = self._dragging
            self._clear_drag()
            if was_dragging:
                event.accept()
                return True
        elif (kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape
              and isinstance(watched, QWidget) and watched.window() is self):
            content = self.scroll.widget()
            scale = content.findChild(ScaleControl) if content is not None else None
            if scale is not None and scale.isAncestorOf(watched) and scale._cancel_preview():
                event.accept()
                return True
            self.close()
            return True
        elif (kind == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Enter, Qt.Key.Key_Return)
              and isinstance(watched, QAbstractButton) and watched.window() is self and self.whisper is not None
              and watched is not self.whisper.quit_button):
            self._disarm_quit()
        elif kind == QEvent.Type.WindowDeactivate and watched is self and not self.manager.in_command:
            self._clear_drag()
            if not self.manager.is_pin_focus_transfer(self):
                if self._visible_tuning_hub() is None:
                    self.close()
                else:
                    self._disarm_quit()
                    # Native activation may report the destination after WindowDeactivate.
                    QTimer.singleShot(0, self, self._finish_deactivation)
        return False

    def showEvent(self, event):
        super().showEvent(event)
        self.manager.watch_resources(self._update_resource_summary)

    def closeEvent(self, event):
        self.manager.unwatch_resources(self._update_resource_summary)
        self._clear_drag()
        self._disarm_quit()
        for connection in self._tuning_connections:
            QObject.disconnect(connection)
        self._tuning_connections.clear()
        QApplication.instance().removeEventFilter(self)
        self.dismissed.emit()
        super().closeEvent(event)

    def hideEvent(self, event):
        self.manager.unwatch_resources(self._update_resource_summary)
        self._clear_drag()
        self._disarm_quit()
        super().hideEvent(event)
