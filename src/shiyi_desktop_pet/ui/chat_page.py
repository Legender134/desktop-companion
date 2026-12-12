"""AI conversation, provider credentials, and per-pet persona settings."""

from PySide6.QtCore import QObject, QSignalBlocker
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QCheckBox, QComboBox, QFormLayout, QLineEdit, QPlainTextEdit, QSizePolicy

from ..diagnostic_redaction import redact_draft_credentials, redact_sensitive_text, registered_secrets_snapshot
from ..llm_provider import LLMProviderError, PROVIDER_PRESETS, valid_bearer_key, validate_base_url
from ..persona import PersonaMappingError, parse_persona
from ..secret_store import SecretStoreError, SessionSecretStore, WindowsSecretStore, normalize_origin
from ..settings import validate_ai_settings
from .chat_input import ChatMessageEdit
from .hub_pages import HubPage
from .widgets import SpiritPillButton, label, row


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


class _DestinationLine(QLineEdit):
    def __init__(self, name, accessible_name):
        super().__init__()
        self.setObjectName(name)
        self.setAccessibleName(accessible_name)
        self.setReadOnly(True)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setToolTip("选中文字即可复制完整地址。")

    def setText(self, text):
        if text != self.text():
            super().setText(text)
            self.setCursorPosition(0)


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
        self._editor_scope = None
        self._pet_signature = ()
        self._key_binding = None
        self._typed_key_binding = None
        self._typed_key = ""
        self._typed_key_completed = False
        self._erasing_key = False
        self._edited_provider = None
        self._pending_config = False
        self._persona_signature = None
        self._persona_defaults = {}
        self._conversation_status = ""
        self._transcript_text = ""
        self._control_theme = None
        self.head.addWidget(self.button("服务设置", self._show_provider, name="chatProviderJump", role="quiet"))
        self._build_conversation()
        self._build_provider()
        self._build_persona()
        self.body.addStretch()
        self._service_connections = (
            self.service.changed.connect(self._conversation_changed),
            self.service.scopeChanged.connect(self._scope_changed),
        )
        self.sync()

    def _build_conversation(self):
        frame, layout = self.group("对话")
        target = row()
        target.addWidget(label("聊天对象"))
        self.target = QComboBox()
        self.target.setObjectName("chatTarget")
        self.target.setAccessibleName("聊天对象")
        self.target.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.target.currentIndexChanged.connect(self._target_changed)
        target.addWidget(self.target, 1)
        layout.addLayout(target)
        self.destination = _DestinationLine("chatActiveDestination", "当前生效服务及回复位置")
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
        self.message.textChanged.connect(self._sync_composer)
        self.send = self.button("发送", self._send, name="chatSend", role="primary")
        self.stop = self.button("停止", self._stop, name="chatStop")
        self.clear = self.button("清空记录", self._clear_history, name="chatClearHistory", role="quiet")
        composer.addWidget(self.message, 1)
        for button in (self.send, self.stop, self.clear):
            composer.addWidget(button)
        layout.addLayout(composer)
        drafts = row()
        self.quick_draft = self.button("切换到快捷草稿", self._restore_quick_draft,
                                       name="chatRestoreQuickDraft", role="quiet")
        self.quick_draft.hide()
        drafts.addWidget(self.quick_draft)
        drafts.addStretch()
        layout.addLayout(drafts)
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
        self.draft_destination = _DestinationLine("chatDraftDestination", "编辑中的消息发送地址")
        layout.addWidget(self.draft_destination)
        self.pending_status = label("尚未应用的修改。请保存聊天服务后再发送。", "warning", wrap=True)
        self.pending_status.setObjectName("chatPendingConfig")
        self.pending_status.hide()
        layout.addWidget(self.pending_status)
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
        self.enabled.toggled.connect(self._show_draft)
        self.provider.currentIndexChanged.connect(self._apply_preset)
        self.provider.activated.connect(self._apply_preset)
        self.base_url.textChanged.connect(self._show_draft)
        self.model.textChanged.connect(self._show_draft)
        self.key.textEdited.connect(self._key_edited)
        self.key.textChanged.connect(self._key_changed)
        self.key.editingFinished.connect(self._finish_key_edit)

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
        if self.state.snapshot.by_id(pet_id) is None:
            return
        self._sync_targets(pet_id)
        self._target_changed()

    def _scope_for_target(self):
        pet_id = self.pet_id
        if pet_id and self.state.snapshot.by_id(pet_id) is not None:
            return self.service.draft_scope(pet_id)
        return None

    def _safe_draft(self, text):
        return redact_draft_credentials(text, extra_secrets=(self._draft_secret(),))

    def _draft_secret(self):
        # A partial keystroke already present in the applied public endpoint
        # cannot be saved as its credential. Do not erase every occurrence of
        # that fragment in unrelated drafts as the user corrects a typo.
        if self._applied and any(self._typed_key in value for value in self._applied[1:]):
            return ""
        return self._typed_key

    def _persist_message(self):
        scope = self._editor_scope
        if scope is None:
            return
        pet_id, provider, _, _, generation = scope
        if (self.state.snapshot.by_id(pet_id) is None
                or self.service.credential_generation(provider) != generation):
            self.hub.chat_drafts.pop(scope, None)
            self.hub.quick_drafts.pop(scope, None)
            return
        text = self._safe_draft(self.message.text())
        if text:
            self.hub.chat_drafts[scope] = text
        else:
            self.hub.chat_drafts.pop(scope, None)

    def persist_drafts(self):
        self.discard_typed_key()
        self._persist_message()
        self._persist_persona()
        for connection in self._service_connections:
            QObject.disconnect(connection)
        self._service_connections = ()

    def _bind_editor(self):
        scope = self._scope_for_target()
        if self._editor_scope != scope:
            self._persist_message()
            self._editor_scope = scope
            with QSignalBlocker(self.message):
                self.message.setText(self._safe_draft(self.hub.chat_drafts.get(scope, "")))
        self._sync_quick_drafts()

    def accept_quick_draft(self, scope, text):
        if (scope is None or self.state.snapshot.by_id(scope[0]) is None
                or self.service.credential_generation(scope[1]) != scope[-1] or not text.strip()):
            return False
        text = self._safe_draft(text)
        is_current = scope == self._scope_for_target()
        if is_current:
            self._bind_editor()
        current = self.message.text() if is_current else self.hub.chat_drafts.get(scope, "")
        if not current.strip():
            self.hub.chat_drafts[scope] = text
            if is_current:
                self.message.setText(text)
        elif current != text:
            drafts = self.hub.quick_drafts.setdefault(scope, [])
            if text not in drafts:
                drafts.append(text)
        self._sync_quick_drafts()
        return True

    def _sync_quick_drafts(self):
        self.quick_draft.setVisible(bool(self.hub.quick_drafts.get(self._editor_scope)))

    def _restore_quick_draft(self):
        scope = self._scope_for_target()
        if scope is None or scope != self._editor_scope:
            return
        drafts = self.hub.quick_drafts.get(scope)
        if not drafts:
            return
        restored = drafts.pop(0)
        current = self._safe_draft(self.message.text())
        if current.strip() and current != restored and current not in drafts:
            drafts.append(current)
        if not drafts:
            self.hub.quick_drafts.pop(scope, None)
        self.message.setText(self._safe_draft(restored))
        self._persist_message()
        self._sync_quick_drafts()
        self.message.setFocus()

    def _sync_targets(self, pet_id):
        signature = tuple((pet.pet_id, pet.display_name) for pet in self.state.snapshot.pets)
        with QSignalBlocker(self.target):
            if signature != self._pet_signature:
                self._pet_signature = signature
                self.target.clear()
                for key, name in signature:
                    self.target.addItem(name, key)
            index = self.target.findData(pet_id)
            self.target.setCurrentIndex(max(0, index) if signature else -1)

    def sync(self):
        theme = self.hub.theme
        if theme != self._control_theme:
            self._control_theme = theme
            self.theme = theme
            for button in self.findChildren(SpiritPillButton):
                button.set_theme(theme)
        self._sync_targets(self.hub.chat_pet_id)
        # Preserve text under its previous owner before loading new provider fields.
        self._bind_editor()
        self._sync_persona()
        settings = self.app.settings
        applied = settings.ai_enabled, settings.ai_provider_id, settings.ai_base_url, settings.ai_model
        if self._applied != applied:
            enabled, provider, base, model = applied
            self._applied = applied
            self._edited_provider = provider
            with (QSignalBlocker(self.provider), QSignalBlocker(self.enabled), QSignalBlocker(self.base_url),
                  QSignalBlocker(self.model)):
                self.enabled.setChecked(enabled)
                if self.provider.findData(provider) < 0:
                    self.provider.addItem(provider, provider)
                self.provider.setCurrentIndex(self.provider.findData(provider))
                self.base_url.setText(base)
                self.model.setText(model)
            self._show_draft(reload_key=True)
        self._target_changed()

    def _target_changed(self):
        if self.hub.chat_pet_id != self.pet_id:
            self.hub.chat_pet_id = self.pet_id
            self.persona_status.clear()
        self._bind_editor()
        self._sync_persona()
        self._sync_conversation()

    def _scope_changed(self):
        self.sync()
        self._show_draft(reload_key=True)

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
        snapshot = self.service.snapshot(self.pet_id) if self.pet_id else None
        busy = snapshot is not None and snapshot.busy
        if settings.ai_enabled:
            endpoint = redact_sensitive_text(settings.ai_base_url.rstrip("/"))
            preset = PROVIDER_PRESETS.get(settings.ai_provider_id)
            provider = preset.label if preset else redact_sensitive_text(settings.ai_provider_id)
            model = redact_sensitive_text(settings.ai_model)
            if busy:
                desktop_reply = snapshot.bubble_active and any(
                    pet.instance_id == snapshot.bubble_instance_id for pet in self.app.instance_router.visible_instances()
                )
            else:
                instance = self._matching_instance()
                desktop_reply = instance is not None and instance.voice.voice_subtitles_enabled
            delivery = "桌面字幕与此页显示回复" if desktop_reply else "在此页显示回复"
            self.destination.setText(f"当前生效服务  {delivery} · {provider} · {model} · {endpoint}/chat/completions")
        else:
            self.destination.setText("当前生效服务  AI 聊天尚未启用")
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
        self._conversation_status = "等待回复…" if busy else (
            _ERROR_TEXT.get(error, "聊天服务请求失败，请检查服务设置后重试。") if error else ""
        )
        self._sync_composer()
        self._update_transcript("\n\n".join(lines))

    def _can_send(self):
        scope = self._scope_for_target()
        return (self.app.settings.ai_enabled and self._draft_is_applied()
                and scope is not None and self._editor_scope == scope
                and not self.message.too_long() and not self.service.snapshot(scope[0]).busy)

    def _sync_composer(self):
        self.message.setEnabled(self.app.settings.ai_enabled and self._scope_for_target() is not None)
        self.send.setEnabled(self._can_send())
        status = self.message.length_error() or (
            "聊天服务有尚未应用的修改，发送已暂停。" if self._pending_config else self._conversation_status
        )
        self.chat_status.setText(status)
        self.chat_status.setVisible(bool(status))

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
        raw = self.message.text()
        text = raw.strip()
        if not text or not self._can_send():
            return
        scope = self._editor_scope
        instance = self._matching_instance()
        if self.service.submit(scope[0], text, instance_id=instance.instance_id if instance else None):
            if self.hub.chat_drafts.get(scope) == self._safe_draft(raw):
                self.hub.chat_drafts.pop(scope, None)
            if self._editor_scope == scope and self.message.text() == raw:
                self.message.clear()
                self._persist_message()

    def _stop(self):
        if self.pet_id:
            self.service.cancel(self.pet_id)

    def _clear_history(self):
        if self.pet_id:
            self.service.clear_history(self.pet_id)

    def _apply_preset(self, _index):
        provider = self.provider.currentData()
        if provider == self._edited_provider:
            return
        self._edited_provider = provider
        if self._applied is not None and provider == self._applied[1]:
            base, model = self._applied[2:]
        else:
            preset = PROVIDER_PRESETS.get(provider)
            base, model = (preset.base_url if preset else ""), ""
        with QSignalBlocker(self.base_url), QSignalBlocker(self.model):
            self.discard_typed_key()
            self.base_url.setText(base)
            self.model.setText(model)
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

    def _draft_is_applied(self):
        settings = self.app.settings
        try:
            return (self.enabled.isChecked() == settings.ai_enabled
                    and self._draft_values() == (settings.ai_provider_id, validate_base_url(settings.ai_base_url),
                                                 settings.ai_model))
        except (LLMProviderError, ValueError):
            return False

    def _show_draft(self, *, reload_key=False):
        if self._typed_key:
            binding = self._draft_key_binding(exclude=self._typed_key)
            if binding is not None and self._typed_key_binding != binding:
                self.discard_typed_key()
        self._pending_config = not self._draft_is_applied()
        self.pending_status.setVisible(self._pending_config)
        self._sync_composer()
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
            replaces_other_origin = not present and self.store.has_secret(provider)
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
        status = ("已绑定到此服务地址" if present else missing) + f" · {storage}"
        if replaces_other_origin:
            status += "\n保存新密钥会替换此服务商原地址的密钥，并清除相关灵伴的对话和草稿。"
        self.key_status.setText(status)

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

    def _applied_binding(self):
        settings = self.app.settings
        try:
            return settings.ai_provider_id, normalize_origin(settings.ai_base_url)
        except SecretStoreError:
            return None

    def _check_credential_binding(self, provider, origin):
        if (provider, origin) == self._applied_binding():
            return True
        self.provider_status.setText("请先保存聊天服务，再操作此服务地址的密钥。")
        return False

    def _draft_key_binding(self, *, exclude=""):
        provider = self.provider.currentData()
        raw_url = self.base_url.text().strip()
        try:
            base = validate_base_url(raw_url)
            if exclude and any(redact_sensitive_text(url, extra_secrets=(exclude,)) != url
                               for url in (raw_url, base)):
                return None
            return (provider, normalize_origin(base)) if provider else None
        except (LLMProviderError, SecretStoreError):
            return None

    def _key_edited(self, text):
        self._remember_typed_key(text, editing=True)

    def _key_changed(self, text):
        self._remember_typed_key(text, editing=False)
        self._show_draft()

    def _finish_key_edit(self):
        self._typed_key_completed = bool(self._typed_key)

    def _remember_typed_key(self, text, *, editing):
        value = text.strip()
        previous = self._typed_key
        if value == previous:
            return
        # Retire a removed key on the first deletion. Later deletions in the
        # same edit only shorten the prefix of that already redacted key.
        erasing = editing and previous.startswith(value)
        composing = (editing and not self._typed_key_completed
                     and (value.startswith(previous) or (erasing and self._erasing_key)))
        retired = self._draft_secret() if previous and not composing else ""
        self._typed_key = value
        if not value:
            self._typed_key_binding = None
        elif not previous:
            self._typed_key_binding = self._draft_key_binding()
        self._typed_key_completed = bool(value) and not editing
        self._erasing_key = erasing
        if retired:
            self._redact_drafts(retired)
        if not value:
            with QSignalBlocker(self.key):
                self.key.setText("")

    def _redact_drafts(self, *secrets):
        if not any(secrets):
            return

        def redact(text):
            return redact_draft_credentials(text, extra_secrets=secrets)

        # Work on the editors before the key stops being reachable through the
        # password field or the credential store's redaction registry.
        for editor in (self.message, self.base_url, self.model, *self.persona_fields.values()):
            current = _text(editor)
            cleaned = redact(current)
            with QSignalBlocker(editor):
                if isinstance(editor, QLineEdit):
                    if current != cleaned or editor.isUndoAvailable() or editor.isRedoAvailable():
                        cursor = editor.cursorPosition()
                        editor.setText(cleaned)
                        editor.setCursorPosition(min(cursor, editor.cursorPosition()))
                elif current != cleaned:
                    editor.setPlainText(cleaned)
                else:
                    editor.document().clearUndoRedoStacks()
        for scope, message in self.hub.chat_drafts.items():
            self.hub.chat_drafts[scope] = redact(message)
        for drafts in self.hub.quick_drafts.values():
            drafts[:] = [redact(message) for message in drafts]
        for fields in self.hub.persona_drafts.values():
            for name, text in fields.items():
                fields[name] = redact(text)
        for field in ("feedback_content", "feedback_contact"):
            current = getattr(self.hub, field)
            cleaned = redact(current)
            if cleaned != current:
                setattr(self.hub, field, cleaned)
                self.hub.feedback_revision += 1
        quick = self.hub.manager.chat_input
        if quick is not None:
            quick.redact_drafts(*secrets)

    def discard_typed_key(self, *secrets):
        self._redact_drafts(self._draft_secret(), *secrets)
        self._typed_key = ""
        self._typed_key_binding = None
        self._typed_key_completed = False
        self._erasing_key = False
        with QSignalBlocker(self.key):
            self.key.setText("")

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
            origin = normalize_origin(base)
            if not self._check_credential_binding(provider, origin):
                return
            if self._typed_key_binding != (provider, origin):
                self.discard_typed_key()
                self._show_draft()
                self.provider_status.setText("此密钥对应的服务地址已变更，请重新输入。")
                return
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
            old_secrets = registered_secrets_snapshot()
            self.service.change_credentials(provider, lambda: self.store.set_secret(provider, secret, origin=origin))
        except (LLMProviderError, SecretStoreError, ValueError):
            self.provider_status.setText("无法保存密钥。请检查服务地址并从公开字段中移除密钥。")
            return
        self.discard_typed_key(*old_secrets)
        self._show_draft(reload_key=True)
        self.provider_status.setText("已保存密钥。")

    def _clear_key(self):
        try:
            provider, base, _ = self._draft_values()
            origin = normalize_origin(base)
            if not self._check_credential_binding(provider, origin):
                return
            saved = self.store.get_secret(provider, origin=origin)
            if saved is not None:
                self.service.change_credentials(provider, lambda: self.store.delete_secret(provider, origin=origin))
        except (LLMProviderError, SecretStoreError, ValueError):
            self.provider_status.setText("无法清除此服务地址的密钥。")
            return
        self.discard_typed_key(saved)
        self._show_draft(reload_key=True)
        self.provider_status.setText("已清除此服务地址的密钥。")

    def _persist_persona(self):
        if self._persona_signature is None:
            return
        pet_id, _ = self._persona_signature
        if not pet_id or self.state.snapshot.by_id(pet_id) is None:
            self.hub.persona_drafts.pop(pet_id, None)
            return
        fields = {name: self._safe_draft(_text(editor)) for name, editor in self.persona_fields.items()}
        if fields != self._persona_defaults:
            self.hub.persona_drafts[pet_id] = fields
        else:
            self.hub.persona_drafts.pop(pet_id, None)

    def _sync_persona(self):
        scope = self._scope_for_target()
        pet_id = scope[0] if scope is not None else None
        self.persona_group.setEnabled(pet_id is not None)
        persona = self.app.ai_persona(pet_id).to_dict() if pet_id else {}
        signature = pet_id, persona
        if signature == self._persona_signature:
            return
        self._persist_persona()
        self._persona_signature = signature
        defaults = {}
        for name in self.persona_fields:
            value = persona.get(name, "")
            if isinstance(value, dict):
                value = "\n".join(f"{tag} = {action}" for tag, action in value.items())
            defaults[name] = value
        self._persona_defaults = defaults
        draft = self.hub.persona_drafts.get(pet_id, defaults)
        for name, editor in self.persona_fields.items():
            value = self._safe_draft(draft[name]) if draft is not defaults else defaults[name]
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
        except PersonaMappingError as error:
            message = (
                "别名与已有动作 ID 同名时，必须指向同一个动作。"
                if error.code == "alias_conflict"
                else "动作映射中包含当前角色无法用于聊天的动作。"
            )
            self.persona_status.setText(message)
            return
        except ValueError:
            self.persona_status.setText("请检查角色设定长度、内容和动作 ID。")
            return
        except OSError:
            self.persona_status.setText("无法保存角色设定。")
            return
        self.hub.persona_drafts.pop(self.pet_id, None)
        self._persona_signature = None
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
        self.hub.persona_drafts.pop(self.pet_id, None)
        self._persona_signature = None
        self._sync_persona()
        self.persona_status.setText("已恢复此灵伴的默认角色设定。")
