"""AI conversation, provider credentials, and per-pet persona settings."""

from PySide6.QtCore import QSignalBlocker
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QCheckBox, QComboBox, QFormLayout, QLineEdit, QPlainTextEdit

from ..diagnostic_redaction import redact_sensitive_text
from ..llm_provider import LLMProviderError, PROVIDER_PRESETS, valid_bearer_key, validate_base_url
from ..persona import parse_persona
from ..secret_store import SecretStoreError, SessionSecretStore, WindowsSecretStore, normalize_origin
from ..settings import validate_ai_settings
from .chat_input import ChatMessageEdit
from .hub_pages import HubPage
from .widgets import label, row


_ERROR_TEXT = {
    "busy": "请等待当前回复完成。",
    "cancelled": "回复已停止。",
    "credentials": "密钥缺失或不可用，请检查服务设置。",
    "disabled": "请先在下方启用 AI 聊天。",
    "empty_input": "请输入消息。",
    "input_too_long": "消息过长，请缩短后重试。",
    "invalid_config": "请检查服务地址和模型 ID。",
    "stale_target": "该桌面灵伴已变更，请重新选择。",
    "connect_timeout": "连接聊天服务超时。",
    "read_timeout": "等待聊天服务回复超时。",
    "total_timeout": "本次聊天请求超时。",
    "redirect": "聊天服务返回了不受支持的重定向。",
    "empty_response": "聊天服务未返回文字。",
    "incomplete_response": "聊天服务提前结束了回复。",
    "event_too_large": "聊天服务返回的数据过长。",
    "response_too_large": "聊天服务返回的数据过长。",
}


def _field(form, title, name, *, maximum=None, multiline=False):
    editor = QPlainTextEdit() if multiline else QLineEdit()
    editor.setObjectName(name)
    editor.setAccessibleName(title)
    if multiline:
        editor.setFixedHeight(70)
    elif maximum is not None:
        editor.setMaxLength(maximum)
    form.addRow(title, editor)
    return editor


def _text(editor):
    return editor.text() if isinstance(editor, QLineEdit) else editor.toPlainText()


def _parse_mapping(text):
    mapping = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        tag, separator, action = map(str.strip, line.partition("="))
        if not separator or not tag or not action or tag in mapping:
            raise ValueError("Invalid persona mapping.")
        mapping[tag] = action
    return mapping


class AIChatPage(HubPage):
    def __init__(self, hub):
        super().__init__(hub, "聊天")
        self.app = self.state.app
        self.service = self.app.ai_conversation
        self.store = self.app.secret_store
        self._applied = None
        self._pet_signature = ()
        self._key_binding = None
        self._persona_signature = None
        self._transcript_text = ""
        self._control_theme = None
        self.head.addWidget(self.button("服务设置", self._show_provider, name="chatProviderJump", role="quiet"))
        self._build_conversation()
        self._build_provider()
        self._build_persona()
        self.body.addStretch()
        self.service.changed.connect(self._conversation_changed)
        self.sync()

    def _build_conversation(self):
        frame, layout = self.group("对话")
        target = row()
        target.addWidget(label("聊天对象"))
        self.target = QComboBox()
        self.target.setObjectName("chatTarget")
        self.target.setAccessibleName("聊天对象")
        self.target.currentIndexChanged.connect(self._target_changed)
        target.addWidget(self.target, 1)
        layout.addLayout(target)
        self.destination = label("", "caption", wrap=True)
        self.destination.setObjectName("chatActiveDestination")
        layout.addWidget(self.destination)
        self.transcript = QPlainTextEdit()
        self.transcript.setObjectName("chatTranscript")
        self.transcript.setAccessibleName("本次会话的对话记录")
        self.transcript.setReadOnly(True)
        self.transcript.setPlaceholderText("对话记录保留在本次会话中")
        self.transcript.setMinimumHeight(156)
        layout.addWidget(self.transcript)
        composer = row(gap=5)
        self.message = ChatMessageEdit()
        self.message.setObjectName("chatMessage")
        self.message.sendRequested.connect(self._send)
        self.send = self.button("发送", self._send, name="chatSend", role="primary")
        self.stop = self.button("停止", self._stop, name="chatStop")
        self.clear = self.button("清空记录", self._clear_history, name="chatClearHistory", role="quiet")
        composer.addWidget(self.message, 1)
        for button in (self.send, self.stop, self.clear):
            composer.addWidget(button)
        layout.addLayout(composer)
        self.chat_status = label("", "warning", wrap=True)
        self.chat_status.setObjectName("chatStatus")
        layout.addWidget(self.chat_status)
        self.body.addWidget(frame)

    def _build_provider(self):
        self.provider_group, layout = self.group("聊天服务")
        self.enabled = QCheckBox("启用 AI 聊天，并允许将聊天内容发送至下方服务地址")
        self.enabled.setObjectName("chatEnabled")
        layout.addWidget(self.enabled)
        layout.addWidget(label("发送内容包括当前消息、所选灵伴的角色设定和该会话近期完整对话。", "caption", wrap=True))
        fields = QFormLayout()
        self.provider = QComboBox()
        self.provider.setAccessibleName("服务商")
        self.provider.setObjectName("chatProvider")
        for provider_id, preset in PROVIDER_PRESETS.items():
            self.provider.addItem(preset.label, provider_id)
        fields.addRow("服务商", self.provider)
        self.base_url = _field(fields, "服务基础地址", "chatBaseURL", maximum=2048)
        self.model = _field(fields, "模型 ID", "chatModel", maximum=256)
        self.key = _field(fields, "API 密钥", "chatAPIKey", maximum=4096)
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("输入新密钥")
        layout.addLayout(fields)
        self.draft_destination = label("", "caption", wrap=True)
        self.draft_destination.setObjectName("chatDraftDestination")
        layout.addWidget(self.draft_destination)
        self.key_status = label("", "caption", wrap=True)
        self.key_status.setObjectName("chatKeyStatus")
        layout.addWidget(self.key_status)
        controls = row()
        controls.addWidget(self.button("保存聊天服务", self._save_config, name="chatSaveConfig", role="primary"))
        controls.addWidget(self.button("保存密钥", self._save_key, name="chatSaveKey"))
        controls.addWidget(self.button("清除密钥", self._clear_key, name="chatClearKey", role="quiet"))
        controls.addStretch()
        layout.addLayout(controls)
        self.provider_status = label("", "warning", wrap=True)
        self.provider_status.setObjectName("chatProviderStatus")
        layout.addWidget(self.provider_status)
        self.body.addWidget(self.provider_group)
        self.provider.activated.connect(self._apply_preset)
        self.base_url.textChanged.connect(self._show_draft)
        self.model.textChanged.connect(self._show_draft)
        self.key.textChanged.connect(self._show_draft)

    def _build_persona(self):
        self.persona_group, layout = self.group("灵伴角色设定")
        fields = QFormLayout()
        self.persona_fields = {
            "name": _field(fields, "称呼", "chatPersonaName", maximum=64),
            "style": _field(fields, "语气", "chatPersonaStyle", multiline=True),
            "background": _field(fields, "背景", "chatPersonaBackground", multiline=True),
            "greeting": _field(fields, "问候语", "chatPersonaGreeting", maximum=256),
            "actionHints": _field(fields, "动作标签", "chatPersonaActions", multiline=True),
            "moodActions": _field(fields, "情绪标签", "chatPersonaMoods", multiline=True),
        }
        layout.addLayout(fields)
        layout.addWidget(label("动作和情绪标签每行填写一组“标签 = 动作 ID”。", "caption", wrap=True))
        controls = row()
        controls.addWidget(self.button("保存角色设定", self._save_persona, name="chatSavePersona"))
        controls.addWidget(self.button("恢复默认", self._reset_persona, name="chatResetPersona", role="quiet"))
        controls.addStretch()
        layout.addLayout(controls)
        self.persona_status = label("", "warning", wrap=True)
        self.persona_status.setObjectName("chatPersonaStatus")
        layout.addWidget(self.persona_status)
        self.body.addWidget(self.persona_group)

    def _show_provider(self):
        self.hub.scroll.ensureWidgetVisible(self.provider_group)
        self.enabled.setFocus()

    @property
    def pet_id(self):
        return self.target.currentData()

    def select_pet(self, pet_id):
        index = self.target.findData(pet_id)
        if index >= 0:
            self.target.setCurrentIndex(index)

    def sync(self):
        theme = self.hub.theme
        if theme != self._control_theme:
            self._control_theme = theme
            self.setStyleSheet(f"""
                QComboBox {{ background: {theme.canvas}; border: 1px solid {theme.line};
                    border-radius: 6px; padding: 4px 6px; }}
                QComboBox:focus {{ border-color: {theme.accent}; }}
                QComboBox QAbstractItemView {{ background: {theme.panel}; color: {theme.text};
                    selection-background-color: {theme.accent}; selection-color: {theme.on_accent}; }}
            """)
        pets = self.state.snapshot.pets
        signature = tuple((p.pet_id, p.display_name) for p in pets)
        if signature != self._pet_signature:
            self._pet_signature = signature
            with QSignalBlocker(self.target):
                self.target.clear()
                for pet_id, name in signature:
                    self.target.addItem(name, pet_id)
                self.select_pet(self.hub.chat_pet_id)
            self._target_changed()
        settings = self.app.settings
        applied = settings.ai_enabled, settings.ai_provider_id, settings.ai_base_url, settings.ai_model
        if self._applied != applied:
            self._applied = applied
            enabled, provider, base, model = applied
            self.enabled.setChecked(enabled)
            if self.provider.findData(provider) < 0:
                self.provider.addItem(provider, provider)
            self.provider.setCurrentIndex(self.provider.findData(provider))
            with QSignalBlocker(self.base_url), QSignalBlocker(self.model):
                self.base_url.setText(base)
                self.model.setText(model)
            self._show_draft()
        self._sync_persona()
        self._sync_conversation()

    def _target_changed(self):
        if self.hub.chat_pet_id != self.pet_id:
            self.hub.chat_pet_id = self.pet_id
            self.message.clear()
        self.persona_status.clear()
        self._sync_persona()
        self._sync_conversation()

    def _matching_instance(self):
        visible = self.app.instance_router.visible_instances()
        own = self.state.instance
        if own in visible and own.pet_id == self.pet_id:
            return own
        return next((pet for pet in visible if pet.pet_id == self.pet_id), None)

    def _conversation_changed(self, pet_id):
        if pet_id == self.pet_id:
            self._sync_conversation()

    def _sync_conversation(self):
        settings = self.app.settings
        if settings.ai_enabled:
            endpoint = redact_sensitive_text(settings.ai_base_url.rstrip("/"))
            preset = PROVIDER_PRESETS.get(settings.ai_provider_id)
            provider = preset.label if preset else redact_sensitive_text(settings.ai_provider_id)
            model = redact_sensitive_text(settings.ai_model)
            delivery = "已选灵伴在桌面上" if self._matching_instance() else "在此页显示回复"
            self.destination.setText(f"{provider} · {model} · {delivery}\n{endpoint}/chat/completions")
        else:
            self.destination.setText("AI 聊天尚未启用")
        snapshot = self.service.snapshot(self.pet_id) if self.pet_id else None
        busy = snapshot is not None and snapshot.busy
        self.message.setEnabled(settings.ai_enabled and self.pet_id is not None)
        self.send.setEnabled(self.message.isEnabled() and not busy)
        self.stop.setEnabled(busy)
        self.clear.setEnabled(bool(snapshot and (snapshot.messages or snapshot.incomplete or busy)))
        lines = []
        if snapshot is not None:
            companion = self.target.currentText()
            for message in snapshot.messages:
                name = "你" if message.role == "user" else companion
                lines.append(f"{name}：{message.content}")
            if snapshot.partial_text:
                lines.append(f"{companion}：{snapshot.partial_text}")
            if snapshot.incomplete is not None:
                item = snapshot.incomplete
                lines.append(f"你：{item.user_text}")
                lines.append(f"{companion}（未完成）：{item.assistant_text}")
        error = snapshot.error_code if snapshot else None
        if error is None and snapshot and snapshot.incomplete:
            error = snapshot.incomplete.reason
        self.chat_status.setText("等待回复…" if busy else (
            _ERROR_TEXT.get(error, "聊天服务请求失败，请检查服务设置后重试。") if error else ""
        ))
        self.chat_status.setVisible(bool(self.chat_status.text()))
        self._update_transcript("\n\n".join(lines))

    def _update_transcript(self, text):
        previous = self._transcript_text
        if previous == text:
            return
        scroll = self.transcript.verticalScrollBar()
        position = scroll.value()
        at_end = position == scroll.maximum()
        if previous and text.startswith(previous):
            cursor = QTextCursor(self.transcript.document())
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.insertText(text[len(previous):])
        else:
            self.transcript.setPlainText(text)
        self._transcript_text = text
        scroll.setValue(scroll.maximum() if at_end else position)

    def _send(self):
        text = self.message.text().strip()
        if not text or not self.send.isEnabled():
            return
        instance = self._matching_instance()
        if self.service.submit(self.pet_id, text, instance_id=instance.instance_id if instance else None):
            self.message.clear()

    def _stop(self):
        if self.pet_id:
            self.service.cancel(self.pet_id)

    def _clear_history(self):
        if self.pet_id:
            self.service.clear_history(self.pet_id)

    def _apply_preset(self, _index):
        provider = self.provider.currentData()
        if self._applied is not None and provider == self._applied[1]:
            base, model = self._applied[2:]
        else:
            preset = PROVIDER_PRESETS.get(provider)
            base, model = (preset.base_url if preset else ""), ""
        with QSignalBlocker(self.base_url), QSignalBlocker(self.model), QSignalBlocker(self.key):
            self.base_url.setText(base)
            self.model.setText(model)
            self.key.clear()
        self.provider_status.clear()
        self._show_draft()

    def _draft_values(self):
        provider = self.provider.currentData()
        base = self.base_url.text().strip()
        model = self.model.text().strip()
        typed_key = self.key.text().strip()
        normalized = validate_base_url(base)
        if not provider or any(redact_sensitive_text(value, extra_secrets=(typed_key,)) != value
                               for value in (provider, base, normalized, model)):
            raise ValueError("Invalid public chat settings.")
        return provider, normalized, model

    def _show_draft(self, *, reload_key=False):
        try:
            provider, base, _ = self._draft_values()
            origin = normalize_origin(base)
        except (LLMProviderError, SecretStoreError, ValueError):
            self.draft_destination.setText("请输入有效且不含密钥的服务地址和模型 ID。")
            self.key_status.clear()
            self._key_binding = None
            return
        self.draft_destination.setText(f"消息发送地址  {base}/chat/completions")
        if self._key_binding == (provider, origin) and not reload_key:
            return
        self._key_binding = provider, origin
        try:
            present = self.store.has_secret(provider, origin=origin)
        except SecretStoreError:
            self.key_status.setText("无法读取此服务地址的密钥。")
            return
        preset = PROVIDER_PRESETS.get(provider)
        missing = "需配置密钥" if preset and preset.requires_api_key else "未配置密钥（可选）"
        if isinstance(self.store, WindowsSecretStore):
            storage = "已安全保存 (DPAPI)" if present else "支持 Windows DPAPI 加密保存"
        elif isinstance(self.store, SessionSecretStore):
            storage = "仅本次会话"
        else:
            storage = "由已配置的密钥存储管理"
        self.key_status.setText(("已绑定到此服务地址" if present else missing) + f" · {storage}")

    def _save_config(self):
        try:
            provider, base, model = self._draft_values()
            validate_ai_settings(provider, base, model)
            self.app.save_ai_settings(ai_enabled=self.enabled.isChecked(), ai_provider_id=provider,
                                      ai_base_url=base, ai_model=model)
        except (LLMProviderError, ValueError):
            self.provider_status.setText("请检查服务地址和模型 ID。密钥应填入独立的密钥框。")
            return
        except OSError:
            self.provider_status.setText("无法保存聊天服务设置。")
            return
        self.sync()
        self.provider_status.setText("已保存聊天服务设置。")

    def _save_key(self):
        secret = self.key.text().strip()
        if not secret:
            self.provider_status.setText("请输入要保存的密钥。")
            return
        if not valid_bearer_key(secret):
            self.provider_status.setText("密钥只能包含无空格的 ASCII 可见字符。")
            return
        try:
            provider, base, _ = self._draft_values()
            # Also protect the plan already in use when replacing its key.
            settings = self.app.settings
            public_values = [settings.ai_provider_id, settings.ai_base_url, settings.ai_model]
            for persona in settings.ai_persona_overrides.values():
                for value in persona.to_dict().values():
                    if isinstance(value, str):
                        public_values.append(value)
                    else:
                        public_values.extend(value.keys())
                        public_values.extend(value.values())
            if any(redact_sensitive_text(value, extra_secrets=(secret,)) != value for value in public_values):
                raise ValueError("Credential appears in current chat settings.")
            origin = normalize_origin(base)
            self.service.change_credentials(provider, lambda: self.store.set_secret(provider, secret, origin=origin))
        except (LLMProviderError, SecretStoreError, ValueError):
            self.provider_status.setText("无法保存密钥。请检查服务地址并从公开字段中移除密钥。")
            return
        self.key.clear()
        self._show_draft(reload_key=True)
        self.provider_status.setText("已保存密钥。")

    def _clear_key(self):
        try:
            provider, base, _ = self._draft_values()
            origin = normalize_origin(base)
            if self.store.has_secret(provider, origin=origin):
                self.service.change_credentials(provider, lambda: self.store.delete_secret(provider, origin=origin))
        except (LLMProviderError, SecretStoreError, ValueError):
            self.provider_status.setText("无法清除此服务地址的密钥。")
            return
        self.key.clear()
        self._show_draft(reload_key=True)
        self.provider_status.setText("已清除此服务地址的密钥。")

    def _sync_persona(self):
        self.persona_group.setEnabled(self.pet_id is not None)
        persona = self.app.ai_persona(self.pet_id).to_dict() if self.pet_id else {}
        signature = self.pet_id, persona
        if signature == self._persona_signature:
            return
        self._persona_signature = signature
        for name, editor in self.persona_fields.items():
            value = persona.get(name, "")
            if isinstance(value, dict):
                value = "\n".join(f"{tag} = {action}" for tag, action in value.items())
            if isinstance(editor, QLineEdit):
                editor.setText(value)
            else:
                editor.setPlainText(value)

    def _save_persona(self):
        if not self.pet_id:
            return
        try:
            raw = {name: _text(editor) for name, editor in self.persona_fields.items()}
            key = self.key.text().strip()
            if any(redact_sensitive_text(value, extra_secrets=(key,)) != value for value in raw.values()):
                raise ValueError("Credential appears in persona.")
            for field in ("actionHints", "moodActions"):
                raw[field] = _parse_mapping(raw[field])
            self.app.save_ai_persona(self.pet_id, parse_persona(raw))
        except ValueError:
            self.persona_status.setText("请检查角色设定长度、内容和动作 ID。")
            return
        except OSError:
            self.persona_status.setText("无法保存角色设定。")
            return
        self._sync_persona()
        self.persona_status.setText("已保存此灵伴的角色设定。")

    def _reset_persona(self):
        if not self.pet_id:
            return
        try:
            self.app.save_ai_persona(self.pet_id, None)
        except (OSError, ValueError):
            self.persona_status.setText("无法恢复默认角色设定。")
            return
        self._persona_signature = None
        self._sync_persona()
        self.persona_status.setText("已恢复此灵伴的默认角色设定。")
