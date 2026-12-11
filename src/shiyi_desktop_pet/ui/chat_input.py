"""An IME-aware message input and a composer anchored beside a pet."""

from PySide6.QtCore import QEvent, QRectF, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QLineEdit, QWidget

from ..ai_conversation import MAX_CHAT_INPUT_CHARS
from .placement import place_popover_near_pet
from .theme import stylesheet
from .widgets import SpiritPillButton, column, label, row, surface


_ENTER = (Qt.Key.Key_Return, Qt.Key.Key_Enter)


class ChatMessageEdit(QLineEdit):
    sendRequested = Signal()
    escapeRequested = Signal()

    def __init__(self):
        super().__init__()
        self._preedit = False
        self.setMaxLength(MAX_CHAT_INPUT_CHARS * 2)  # Qt counts UTF-16 units.
        self.setAccessibleName("聊天消息")
        self.setPlaceholderText("输入消息，按 Enter 发送")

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
        header.addWidget(label(self.windowTitle(), "heading"), 1)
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
        composer.addWidget(self.send)
        body.addLayout(composer)
        self.status = label("", "warning", wrap=True)
        self.status.hide()
        body.addWidget(self.status)
        self._pet.installEventFilter(self)
        self.service.changed.connect(self._conversation_changed)
        self.refresh()

    def open(self):
        self.reanchor()
        self.show()
        self.raise_()
        self.activateWindow()
        self.edit.setFocus(Qt.FocusReason.OtherFocusReason)

    def _is_current(self):
        return (self.state.instance is self._instance and self._generation == self._instance.generation
                and self.state.pet_id == self._pet_id)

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
        if pet_id == self._pet_id:
            self.send.setEnabled(not self.service.snapshot(pet_id).busy)

    def _submit(self):
        text = self.edit.text().strip()
        if not text or not self.send.isEnabled():
            return
        if not self._is_current():
            self.close()
            return
        if self.service.submit(self._pet_id, text, instance_id=self.state.instance_id):
            self.close()
        else:
            self.status.setText("消息未发送。可在对话页查看状态和服务设置。")
            self.status.show()
            self.reanchor()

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
        size = self.sizeHint()
        size.setWidth(max(315, size.width()))
        self.setGeometry(place_popover_near_pet(body, body.center(), size, areas))

    def eventFilter(self, watched, event):
        if watched is self._pet:
            match event.type():
                case QEvent.Type.Hide | QEvent.Type.Close:
                    self.close()
                case QEvent.Type.Move | QEvent.Type.Resize | QEvent.Type.DevicePixelRatioChange:
                    self.reanchor()
                case QEvent.Type.Paint:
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
        self._pet.removeEventFilter(self)
        self.dismissed.emit()
        super().closeEvent(event)
