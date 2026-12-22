"""An IME-aware message input and a composer anchored beside a pet."""

from PySide6.QtCore import QEvent, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QLineEdit, QWidget

from ..ai_conversation import MAX_CHAT_INPUT_CHARS
from ..diagnostic_redaction import redact_draft_credentials
from .placement import place_popover_near_pet
from .theme import stylesheet
from .widgets import ElidedLabel, SpiritPillButton, column, label, row, set_label_role, surface


_ENTER = (Qt.Key.Key_Return, Qt.Key.Key_Enter)


class ChatMessageEdit(QLineEdit):
    sendRequested = Signal()
    escapeRequested = Signal()

    def __init__(self):
        super().__init__()
        self._preedit = False
        # Validate the complete, stripped message in Python. A UTF-16 cutoff
        # could silently drop a non-space suffix after a long run of spaces.
        self.setMaxLength(2**31 - 1)
        self.setAccessibleName("聊天消息")
        self.setPlaceholderText("输入消息，按 Enter 发送")

    def too_long(self):
        return len(self.text().strip()) > MAX_CHAT_INPUT_CHARS

    def length_error(self):
        return f"消息过长，请缩短至 {MAX_CHAT_INPUT_CHARS} 个字符以内。" if self.too_long() else ""

    def inputMethodEvent(self, event):
        self._preedit = bool(event.preeditString())
        super().inputMethodEvent(event)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._preedit = False

    def event(self, event):
        if event.type() == QEvent.Type.ShortcutOverride and event.key() in (*_ENTER, Qt.Key.Key_Escape):
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event):
        key = event.key()
        if key in (*_ENTER, Qt.Key.Key_Escape):
            event.accept()
            # The platform IME handles candidate selection or cancellation.
            # A key event delivered during preedit must not act on the editor.
            if not self._preedit and not event.isAutoRepeat():
                if key in _ENTER:
                    self.sendRequested.emit()
                else:
                    self.escapeRequested.emit()
            return
        super().keyPressEvent(event)


class PetChatInput(QWidget):
    dismissed = Signal()

    def __init__(self, manager, state):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint)
        self.manager = manager
        self.state = state
        self.service = state.app.ai_conversation
        self._instance = state.instance
        self._pet_id = state.pet_id
        self._generation = self._instance.generation
        self._scope = self.service.draft_scope(self._pet_id)
        self._drafts = {}
        self._pending = None
        self._notice = ""
        self._notice_tone = "info"
        self._handed_off_to_hub = False
        self._closed = False
        self._pet = self._instance.window
        self._body = None
        self._theme = None
        self.setObjectName("petChatInput")
        self.setWindowTitle(f"与{state.catalog.display_name}聊天")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)

        panel = surface()
        outer = column(self, 0)
        outer.addWidget(panel)
        body = column(panel, 9, 5)
        header = row(gap=5)
        title = ElidedLabel(self.windowTitle(), "heading")
        title.setObjectName("petChatTitle")
        header.addWidget(title, 1)
        header.addWidget(SpiritPillButton("对话记录", self._open_hub, name="petChatHistory", role="quiet"))
        header.addWidget(SpiritPillButton("关闭", self.close, name="petChatClose", role="quiet"))
        body.addLayout(header)
        self.edit = ChatMessageEdit()
        self.edit.setObjectName("petChatMessage")
        self.edit.sendRequested.connect(self._submit)
        self.edit.escapeRequested.connect(self.close)
        composer = row(gap=5)
        composer.addWidget(self.edit, 1)
        self.send = SpiritPillButton("发送", self._submit, name="petChatSend", role="primary")
        self.stop = SpiritPillButton("停止", self._stop, name="petChatStop")
        self.stop.hide()
        composer.addWidget(self.send)
        composer.addWidget(self.stop)
        body.addLayout(composer)
        self.status = label("", "info", wrap=True)
        self.status.hide()
        body.addWidget(self.status)
        saved_draft = manager.pop_saved_quick_draft(self._scope)
        if saved_draft:
            self.edit.setText(redact_draft_credentials(saved_draft))
        self.edit.textChanged.connect(self._update_controls)
        self._pet.installEventFilter(self)
        self._body_anchor_connected = False
        if hasattr(self._pet, "body_anchor_changed"):
            self._pet.body_anchor_changed.connect(self._on_body_anchor_changed)
            self._body_anchor_connected = True
        self.service.changed.connect(self._conversation_changed)
        self.service.scopeChanged.connect(self._scope_changed)
        self.refresh()

    def open(self):
        self.reanchor()
        self.show()
        self.raise_()
        self.activateWindow()
        self.edit.setFocus(Qt.FocusReason.OtherFocusReason)

    def _is_current(self):
        return (not self._closed and self.state.instance is self._instance
                and not self._instance.is_stale(self._generation)
                and self.state.pet_id == self._pet_id)

    def _scope_changed(self):
        if self._closed:
            return
        if not self.state.app.settings.ai_enabled or not self._is_current():
            self.close()
            return
        scope = self.service.draft_scope(self._pet_id)
        for old in tuple(self._drafts):
            if self.service.credential_generation(old[1]) != old[-1]:
                del self._drafts[old]
        if scope != self._scope:
            old = self._scope
            if self.service.credential_generation(old[1]) == old[-1] and self.edit.text():
                self._drafts[old] = redact_draft_credentials(self.edit.text())
            self._scope, self._pending = scope, None
            restored = self._drafts.pop(scope, "")
            self._notice = "已恢复此服务的快捷草稿。" if restored else "聊天服务或账户已变更，请重新输入。"
            self._notice_tone = "info" if restored else "warning"
            # clear() is undoable, even when a previous send left the field empty.
            self.edit.setText(redact_draft_credentials(restored))
            self._update_controls()

    def redact_drafts(self, *secrets):
        def protect(text):
            return redact_draft_credentials(text, extra_secrets=secrets)

        for scope, draft in self._drafts.items():
            self._drafts[scope] = protect(draft)
        if self._pending is not None:
            request_id, scope, text = self._pending
            self._pending = request_id, scope, protect(text)
        cleaned = protect(self.edit.text())
        if cleaned != self.edit.text() or self.edit.isUndoAvailable() or self.edit.isRedoAvailable():
            position = self.edit.cursorPosition()
            self.edit.setText(cleaned)
            self.edit.setCursorPosition(min(position, self.edit.cursorPosition()))

    def refresh(self):
        if not self._is_current() or not self.state.app.settings.ai_enabled:
            self.close()
            return
        theme = self.state.theme()
        if theme != self._theme:
            self._theme = theme
            self.setStyleSheet(stylesheet(theme))
            self.reanchor()
        self._conversation_changed(self._pet_id)

    def _conversation_changed(self, pet_id):
        if pet_id != self._pet_id or not self._is_current():
            return
        snapshot = self.service.snapshot(pet_id)
        if self._pending is not None and not snapshot.busy:
            (request_id, scope, text), self._pending = self._pending, None
            if request_id == snapshot.request_id and scope == self.service.draft_scope(pet_id):
                failed = snapshot.incomplete
                if failed is None:
                    self._notice = "已收到回复，可打开「对话记录」查看。"
                    self._notice_tone = "success"
                elif failed.reason == "cancelled":
                    self._notice = "回复已停止。"
                    self._notice_tone = "warning"
                else:
                    self._notice = self._error_text(failed.reason)
                    self._notice_tone = "error"
                    if not self.edit.text():
                        self.edit.setText(text)
                    else:
                        self._notice += " 原消息可在对话记录中查看。"
        self._update_controls()

    @staticmethod
    def _error_text(code):
        if code == "credentials":
            return "密钥缺失或不可用，请打开「对话记录」前往聊天服务设置。"
        if code == "busy":
            return "聊天服务正忙，请稍后重试。"
        if code in {"connect_timeout", "read_timeout", "total_timeout"}:
            return "聊天请求超时，请检查网络后重试。"
        if code in {"http_status", "invalid_config", "disabled"}:
            return "服务未接受消息，请打开「对话记录」检查聊天服务设置。"
        return "消息发送失败，请检查网络和聊天服务设置后重试。"

    def _update_controls(self):
        if self._closed:
            return
        snapshot = self.service.snapshot(self._pet_id)
        problem = self.edit.length_error()
        self.send.setEnabled(not snapshot.busy and not problem)
        self.stop.setVisible(snapshot.busy)
        self.stop.setEnabled(snapshot.busy)
        notice = self._notice
        tone = self._notice_tone
        if snapshot.busy:
            here = snapshot.bubble_instance_id == self.state.instance_id
            notice = "正在回复…" if here else "等待回复，可在「对话记录」中查看。"
            tone = "info"
        if problem:
            message, tone = problem, "error"
        else:
            message = notice
        set_label_role(self.status, tone)
        if message != self.status.text():
            self.status.setText(message)
            self.status.setVisible(bool(message))
            self.reanchor()

    def _stop(self):
        if self._is_current():
            self.service.cancel(self._pet_id)

    def _submit(self):
        text = self.edit.text()
        if not text.strip() or self.edit.too_long() or not self.send.isEnabled():
            return
        if not self._is_current():
            self.close()
            return
        scope = self._scope
        if scope != self.service.draft_scope(self._pet_id):
            self._scope_changed()
            return
        accepted = self.service.submit(self._pet_id, text.strip(), instance_id=self.state.instance_id)
        if not self._is_current() or scope != self._scope:
            return
        snapshot = self.service.snapshot(self._pet_id)
        if accepted:
            self._pending = snapshot.request_id, scope, text
            self._notice = ""
            if self.edit.text() == text:
                self.edit.setText("")
            self._conversation_changed(self._pet_id)
        else:
            self._notice = self._error_text(snapshot.error_code)
            self._notice_tone = "error"
            self._update_controls()

    def draft(self):
        if self._is_current() and self._scope == self.service.draft_scope(self._pet_id):
            return self._scope, self.edit.text()
        return None

    def drafts_for_hub(self):
        current = self.draft()
        return (*self._drafts.items(), current) if current is not None else ()

    def _open_hub(self):
        self.manager.open_hub("chat", instance_id=self.state.instance_id)

    def _anchor_rect(self):
        return QRectF(self._pet.visible_body_global_rect()).toAlignedRect()

    def reanchor(self):
        body = self._anchor_rect()
        areas = [screen.availableGeometry() for screen in QGuiApplication.screens()]
        if body.isEmpty() or not any(not area.isEmpty() for area in areas):
            return
        self._body = body
        self.ensurePolished()
        width = max(315, self.minimumSizeHint().width())
        size = QSize(width, max(self.minimumSizeHint().height(), self.layout().totalHeightForWidth(width)))
        if not self.layout().hasHeightForWidth():
            size.setHeight(self.sizeHint().height())
        self.setGeometry(place_popover_near_pet(body, body.center(), size, areas, minimum_size=size))

    def _on_body_anchor_changed(self):
        if not self._closed and self._anchor_rect() != self._body:
            self.reanchor()

    def eventFilter(self, watched, event):
        if watched is self._pet:
            match event.type():
                case QEvent.Type.Hide if self._instance._applying_pin:
                    pass
                case QEvent.Type.Hide | QEvent.Type.Close:
                    self.close()
                case QEvent.Type.Show | QEvent.Type.Move | QEvent.Type.Resize | QEvent.Type.DevicePixelRatioChange:
                    self.reanchor()
                case QEvent.Type.Paint if not self._body_anchor_connected:
                    if self._anchor_rect() != self._body:
                        self.reanchor()
        return False

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            event.accept()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event):
        if not self._handed_off_to_hub and self._is_current():
            text = redact_draft_credentials(self.edit.text())
            if text.strip():
                self.manager.save_quick_draft(self._scope, text)
            for scope, draft in self._drafts.items():
                cleaned = redact_draft_credentials(draft)
                if cleaned.strip():
                    self.manager.save_quick_draft(scope, cleaned)
        self._closed = True
        self._pending = None
        self._drafts.clear()
        self._pet.removeEventFilter(self)
        if self._body_anchor_connected:
            try:
                self._pet.body_anchor_changed.disconnect(self._on_body_anchor_changed)
            except (RuntimeError, TypeError):
                pass
            self._body_anchor_connected = False
        self.dismissed.emit()
        super().closeEvent(event)
