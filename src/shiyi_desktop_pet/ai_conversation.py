"""In-memory AI chat sessions and GUI-thread delivery of streamed replies."""

from __future__ import annotations

import re
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from itertools import count
from threading import BoundedSemaphore, Event, Lock, Thread
from typing import TYPE_CHECKING, Literal

from PySide6.QtCore import QObject, QTimer, Qt, Signal, Slot
from shiboken6 import isValid

from .llm_provider import ChatCancellation, ChatCompletionRequest, ChatMessage, CompletionFinish, LLMProviderError, TextDelta

if TYPE_CHECKING:
    from .audio_arbitration import SpeechGrant
    from .llm_provider import LLMProvider
    from .persona import PetPersonaDefinition
    from .pet_instance import PetInstance
    from .settings import AppSettings
    from .voice_controller import VoiceController


MAX_CHAT_INPUT_CHARS = 2000
_MAX_REPLY_CHARS = 8000
_MAX_HISTORY_CHARS = 12000
_MAX_HISTORY_TURNS = 8
_MAX_SESSIONS = 32
_STREAM_UPDATE_MS = 40
_TRANSPORT_SLOTS = BoundedSemaphore(4)
_TAG_VALUE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}\Z")
_TAG_PREFIXES = ("[action:", "[mood:")


class StreamingTagFilter:
    """Strip reserved tags and remember the first eligible action in a reply."""

    def __init__(
        self,
        *,
        actions: Mapping[str, str] | None = None,
        moods: Mapping[str, str] | None = None,
    ) -> None:
        self._allowed = {"action": dict(actions or {}), "mood": dict(moods or {})}
        self._prefix = ""
        self._kind = ""
        self._value = ""
        self._overflow = False
        self._selected: str | None = None

    def feed(self, text: str) -> str:
        visible: list[str] = []
        for char in text:
            if self._kind:
                if char == "]":
                    self._close_tag()
                elif len(self._value) < 64:
                    self._value += char
                else:
                    self._overflow = True
                continue
            if self._prefix or char == "[":
                candidate = self._prefix + char
                prefix = candidate.lower()
                if prefix in _TAG_PREFIXES:
                    self._kind = prefix[1:-1]
                    self._prefix = ""
                elif any(tag.startswith(prefix) for tag in _TAG_PREFIXES):
                    self._prefix = candidate
                else:
                    visible.append(self._prefix)
                    self._prefix = "[" if char == "[" else ""
                    if not self._prefix:
                        visible.append(char)
            else:
                visible.append(char)
        return "".join(visible)

    def _close_tag(self) -> None:
        if self._selected is None and not self._overflow and _TAG_VALUE.fullmatch(self._value):
            self._selected = self._allowed[self._kind].get(self._value)
        self._kind = self._value = ""
        self._overflow = False

    def finish(self) -> str | None:
        """Discard any unfinished tag and return the selected local action ID."""
        self._prefix = self._kind = self._value = ""
        self._overflow = False
        return self._selected


@dataclass(frozen=True, slots=True, repr=False)
class IncompleteTurn:
    user_text: str
    assistant_text: str
    reason: str


@dataclass(frozen=True, slots=True, repr=False)
class ConversationSnapshot:
    messages: tuple[ChatMessage, ...] = ()
    partial_text: str = ""
    busy: bool = False
    error_code: str | None = None
    incomplete: IncompleteTurn | None = None
    request_id: int | None = None
    bubble_instance_id: str | None = None

    @property
    def bubble_active(self) -> bool:
        return self.bubble_instance_id is not None


@dataclass(frozen=True, slots=True)
class _ProviderConfig:
    provider_id: str
    base_url: str
    model: str


@dataclass(frozen=True, slots=True)
class _RequestToken:
    instance_id: str | None
    generation: int | None
    conversation_id: int
    request_id: int


@dataclass(frozen=True, slots=True, repr=False)
class _StreamUpdate:
    text: str
    state: Literal["partial", "finished", "error"]
    action_id: str | None = None
    error_code: str | None = None


class _StreamMailbox:
    """Accumulate deltas until the GUI publishes a snapshot or retires the request."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._value: _StreamUpdate | None = None
        self._fragments: list[str] = []

    def put(self, update: _StreamUpdate) -> bool:
        with self._lock:
            needs_wakeup = self._value is None
            if update.text:
                self._fragments.append(update.text)
            self._value = update
            return needs_wakeup

    def take(self) -> _StreamUpdate | None:
        with self._lock:
            update, self._value = self._value, None
            if update is None:
                return None
            text = "".join(self._fragments)
            if update.state == "finished":
                text = text.strip()
            return _StreamUpdate(text, update.state, update.action_id, update.error_code)


@dataclass(slots=True, repr=False)
class _Request:
    token: _RequestToken
    user: ChatMessage
    target: PetInstance | None
    form_id: str | None
    cancel: ChatCancellation = field(default_factory=ChatCancellation)
    mailbox: _StreamMailbox = field(default_factory=_StreamMailbox)
    partial: str = ""


@dataclass(frozen=True, slots=True)
class _Display:
    voice: VoiceController
    grant: SpeechGrant


@dataclass(slots=True)
class _Conversation:
    id: int
    pet_id: str
    messages: tuple[ChatMessage, ...] = ()
    incomplete: IncompleteTurn | None = None
    error_code: str | None = None
    request: _Request | None = None
    display: _Display | None = None
    last_request_id: int | None = None


def _action_tags(
    persona: PetPersonaDefinition, allowed: tuple[str, ...],
) -> tuple[dict[str, str], dict[str, str]]:
    actions = {action: action for action in allowed if _TAG_VALUE.fullmatch(action)}
    # Existing personas can still have conflicting aliases. Keep direct IDs authoritative for those.
    hints = {name: action for name, action in persona.action_hints.items() if action in actions}
    moods = {name: action for name, action in persona.mood_actions.items() if action in actions}
    return hints | actions, moods


def _persona_message(
    persona: PetPersonaDefinition, actions: Mapping[str, str], moods: Mapping[str, str],
) -> ChatMessage:
    instruction = [
        "你是桌面灵伴。以角色口吻用简洁自然的语言回答用户。",
        f"角色名：{persona.name}",
        f"风格：{persona.style}",
        f"背景：{persona.background}",
        f"问候示例：{persona.greeting}",
    ]
    tags = [f"[action:{name}]" for name in actions] + [f"[mood:{name}]" for name in moods]
    if tags:
        instruction.append("合适时可在回复结尾附加至多一个动作或心情标记。可用标记：" + "、".join(tags))
    return ChatMessage("system", "\n".join(instruction))


def _run_stream(
    provider: LLMProvider,
    completion: ChatCompletionRequest,
    cancel: Event,
    tag_filter: StreamingTagFilter,
    publish: Callable[[_StreamUpdate], None],
) -> None:
    length = 0
    try:
        for event in provider.stream(completion, cancel):
            if cancel.is_set():
                return
            if isinstance(event, TextDelta):
                visible = tag_filter.feed(event.text)
                if not visible:
                    continue
                remaining = _MAX_REPLY_CHARS - length
                if len(visible) > remaining:
                    publish(_StreamUpdate(visible[:remaining], "error", error_code="response_too_large"))
                    return
                length += len(visible)
                publish(_StreamUpdate(visible, "partial"))
            elif isinstance(event, CompletionFinish):
                if event.reason != "stop":
                    raise LLMProviderError("incomplete_response")
                publish(_StreamUpdate("", "finished", action_id=tag_filter.finish()))
                return
        if not cancel.is_set():
            raise LLMProviderError("incomplete_response")
    except LLMProviderError as error:
        publish(_StreamUpdate("", "error", error_code=error.code))
    except Exception:
        publish(_StreamUpdate("", "error", error_code="invalid_response"))


class AIConversationService(QObject):
    """Own chat requests, complete history and optional pet presentation on the GUI thread."""

    changed = Signal(str)
    scopeChanged = Signal()
    _stream_ready = Signal(object)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        settings_supplier: Callable[[], AppSettings],
        provider_factory: Callable[[str, str], LLMProvider],
        resolve_persona: Callable[[str], PetPersonaDefinition],
        lookup_instance: Callable[[str], PetInstance | None],
    ) -> None:
        super().__init__(parent)
        self._settings_supplier = settings_supplier
        self._provider_factory = provider_factory
        self._resolve_persona = resolve_persona
        self._lookup_instance = lookup_instance
        self._sessions: OrderedDict[tuple[str, _ProviderConfig], _Conversation] = OrderedDict()
        self._ids = count(1)
        self._worker_slots = _TRANSPORT_SLOTS
        self._closed = False
        self._configuration = self._read_configuration()
        self._credential_generations: dict[str, int] = {}
        self._stream_ready.connect(self._queue_flush, Qt.ConnectionType.QueuedConnection)
        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._flush_timer.timeout.connect(self._flush)

    def credential_generation(self, provider_id: str) -> int:
        return self._credential_generations.get(provider_id, 0)

    def draft_scope(self, pet_id: str) -> tuple[str, str, str, str, int]:
        # Unsent messages need an account identity even before a session exists.
        _, config = self._read_configuration()
        return (pet_id, config.provider_id, config.base_url, config.model,
                self.credential_generation(config.provider_id))

    def snapshot(self, pet_id: str) -> ConversationSnapshot:
        session = self._current_session(pet_id)
        if session is None:
            return ConversationSnapshot()
        request = session.request
        if request is not None:
            display = session.display
            has_bubble = (display is not None and isValid(display.voice)
                          and display.voice.owns_ai_stream(display.grant))
            return ConversationSnapshot(
                session.messages + (request.user,), request.partial, busy=True,
                request_id=request.token.request_id,
                bubble_instance_id=request.token.instance_id if has_bubble else None,
            )
        return ConversationSnapshot(
            session.messages, error_code=session.error_code, incomplete=session.incomplete,
            request_id=session.last_request_id,
        )

    def submit(self, pet_id: str, text: str, *, instance_id: str | None = None) -> bool:
        if self._closed:
            return False
        self.configuration_changed()
        enabled, config = self._configuration
        session = self._session_for(pet_id, config)
        if session is None or session.request is not None:
            return False
        text = text.strip()
        target = self._lookup_instance(instance_id) if instance_id is not None else None
        if not enabled:
            return self._reject(session, "disabled")
        if not config.model.strip():
            return self._reject(session, "invalid_config")
        if not text:
            return self._reject(session, "empty_input")
        if len(text) > MAX_CHAT_INPUT_CHARS:
            return self._reject(session, "input_too_long")
        if instance_id is not None and (
            target is None or target.pet_id != pet_id or target.is_stale(target.generation)
        ):
            return self._reject(session, "stale_target")

        try:
            provider = self._provider_factory(config.provider_id, config.base_url)
        except LLMProviderError as error:
            return self._reject(session, error.code)
        try:
            persona = self._resolve_persona(pet_id)
        except ValueError:
            return self._reject(session, "stale_target")
        actions, moods = _action_tags(persona, target.chat_action_ids() if target is not None else ())
        user = ChatMessage("user", text)
        token = _RequestToken(
            instance_id, target.generation if target is not None else None, session.id, next(self._ids),
        )
        request = _Request(token, user, target, target.stable_form_id if target is not None else None)
        completion = ChatCompletionRequest(
            config.model, (_persona_message(persona, actions, moods), *session.messages, user),
        )
        if not self._worker_slots.acquire(blocking=False):
            return self._reject(session, "busy")

        started = False
        try:
            self._remove_display(session)
            session.request = request
            session.error_code = None
            session.incomplete = None
            if target is not None:
                grant = target.voice.begin_ai_stream()
                if grant is not None:
                    if session.request is not request:
                        target.voice.cancel_ai_stream(grant)
                        return False
                    session.display = _Display(target.voice, grant)
            if session.request is not request:
                return False
            self._start_worker(provider, completion, request, StreamingTagFilter(actions=actions, moods=moods))
            started = True
        except RuntimeError:
            self._stop(session, "transport")
            return False
        finally:
            if not started:
                self._worker_slots.release()
        self.changed.emit(pet_id)
        return True

    def cancel(self, pet_id: str) -> None:
        session = self._current_session(pet_id)
        if session is not None and session.request is not None:
            self._stop(session, "cancelled")

    def clear_history(self, pet_id: str) -> None:
        _, config = self._configuration
        session = self._sessions.pop((pet_id, config), None)
        if session is not None:
            self._discard(session)
        self.changed.emit(pet_id)

    def invalidate_instance(self, instance_id: str) -> None:
        for session in tuple(self._sessions.values()):
            if session.request is not None and session.request.token.instance_id == instance_id:
                self._stop(session, "cancelled")
            elif session.display is not None and session.display.grant.instance_id == instance_id:
                self._remove_display(session)

    def configuration_changed(self) -> None:
        configuration = self._read_configuration()
        if configuration == self._configuration:
            return
        self._configuration = configuration
        pet_ids = {session.pet_id for session in self._sessions.values()}
        for session in tuple(self._sessions.values()):
            if session.request is not None:
                self._stop(session, "cancelled", notify=False)
            else:
                self._remove_display(session)
        self.scopeChanged.emit()
        for pet_id in pet_ids:
            self.changed.emit(pet_id)

    def change_credentials(self, provider_id: str, write: Callable[[], None]) -> None:
        # A slow credential lookup must see cancellation before it can read a
        # replacement account's key and send a request containing old history.
        stopped = []
        for (_, config), session in tuple(self._sessions.items()):
            if config.provider_id == provider_id and session.request is not None:
                self._stop(session, "cancelled", notify=False)
                stopped.append(session.pet_id)
        try:
            write()
        except Exception:
            for pet_id in stopped:
                self.changed.emit(pet_id)
            raise
        self.credentials_changed(provider_id)

    def credentials_changed(self, provider_id: str) -> None:
        """Give every pet/model using this credential a fresh opaque session ID."""
        self._credential_generations[provider_id] = self.credential_generation(provider_id) + 1
        changed = set()
        for key, session in tuple(self._sessions.items()):
            if key[1].provider_id == provider_id:
                self._discard(session)
                self._sessions[key] = _Conversation(next(self._ids), session.pet_id)
                changed.add(session.pet_id)
        self.scopeChanged.emit()
        for pet_id in changed:
            self.changed.emit(pet_id)

    def shutdown(self) -> None:
        self._closed = True
        self._flush_timer.stop()
        for session in self._sessions.values():
            self._discard(session)
        self._sessions.clear()

    def _read_configuration(self) -> tuple[bool, _ProviderConfig]:
        settings = self._settings_supplier()
        return settings.ai_enabled, _ProviderConfig(
            settings.ai_provider_id, settings.ai_base_url, settings.ai_model,
        )

    def _current_session(self, pet_id: str) -> _Conversation | None:
        _, config = self._configuration
        return self._sessions.get((pet_id, config))

    def _session_for(self, pet_id: str, config: _ProviderConfig) -> _Conversation | None:
        key = (pet_id, config)
        session = self._sessions.get(key)
        if session is None:
            if len(self._sessions) >= _MAX_SESSIONS:
                old_key = next((key for key, item in self._sessions.items() if item.request is None), None)
                if old_key is None:
                    return None
                self._discard(self._sessions.pop(old_key))
            session = self._sessions[key] = _Conversation(next(self._ids), pet_id)
        self._sessions.move_to_end(key)
        return session

    def _reject(self, session: _Conversation, code: str) -> bool:
        session.error_code = code
        self.changed.emit(session.pet_id)
        return False

    def _start_worker(
        self, provider: LLMProvider, completion: ChatCompletionRequest,
        request: _Request, tag_filter: StreamingTagFilter,
    ) -> None:
        token, cancel, mailbox = request.token, request.cancel, request.mailbox
        wake = self._stream_ready
        slots = self._worker_slots

        def publish(update: _StreamUpdate) -> None:
            if not cancel.is_set() and mailbox.put(update):
                try:
                    wake.emit(token)
                except RuntimeError:
                    # The host can exit before a network timeout unwinds.
                    return

        def work() -> None:
            try:
                _run_stream(provider, completion, cancel, tag_filter, publish)
            finally:
                try:
                    cancel.wait_for_transport_exit()
                finally:
                    slots.release()

        Thread(target=work, name="ai-chat", daemon=True).start()

    @Slot(object)
    def _queue_flush(self, token: _RequestToken) -> None:
        if not self._closed and not self._flush_timer.isActive() and any(
            session.request is not None and session.request.token == token
            for session in self._sessions.values()
        ):
            self._flush_timer.start(_STREAM_UPDATE_MS)

    @Slot()
    def _flush(self) -> None:
        if self._closed:
            return
        self.configuration_changed()
        for session in tuple(self._sessions.values()):
            request = session.request
            if request is None:
                continue
            if not self._current_target(session.pet_id, request):
                self._stop(session, "cancelled")
                continue
            update = request.mailbox.take()
            if update is None:
                continue
            request.partial = update.text
            if update.state == "partial":
                if session.display is not None:
                    session.display.voice.update_ai_stream(session.display.grant, update.text)
            elif update.state == "finished" and update.text:
                self._finish(session, request, update)
            else:
                self._stop(session, update.error_code or "empty_response")
                continue
            self.changed.emit(session.pet_id)

    def _current_target(self, pet_id: str, request: _Request) -> bool:
        token = request.token
        if token.instance_id is None:
            return True
        live = self._lookup_instance(token.instance_id)
        return (
            live is not None and live is request.target and live.pet_id == pet_id
            and not live.is_stale(token.generation)
        )

    def _finish(self, session: _Conversation, request: _Request, update: _StreamUpdate) -> None:
        session.request = None
        session.last_request_id = request.token.request_id
        history = session.messages + (request.user, ChatMessage("assistant", update.text))
        history = history[-2 * _MAX_HISTORY_TURNS:]
        while sum(len(message.content) for message in history) > _MAX_HISTORY_CHARS:
            history = history[2:]
        session.messages = history
        if session.display is not None:
            duration_ms = min(8000, max(2000, len(update.text) * 75))
            session.display.voice.end_ai_stream(session.display.grant, update.text, duration_ms=duration_ms)
        target = request.target
        if (
            update.action_id is not None and target is not None and self._current_target(session.pet_id, request)
            and target.stable_form_id == request.form_id and update.action_id in target.chat_action_ids()
        ):
            target.play_chat_action(update.action_id)

    def _stop(self, session: _Conversation, code: str, *, notify: bool = True) -> None:
        request, session.request = session.request, None
        if request is None:
            return
        session.last_request_id = request.token.request_id
        request.cancel.set()
        update = request.mailbox.take()
        text = update.text if update is not None else request.partial
        session.incomplete = IncompleteTurn(request.user.content, text, code)
        session.error_code = None if code == "cancelled" else code
        self._remove_display(session)
        if notify:
            self.changed.emit(session.pet_id)

    def _discard(self, session: _Conversation) -> None:
        if session.request is not None:
            session.request.cancel.set()
            session.request = None
        self._remove_display(session)

    def _remove_display(self, session: _Conversation) -> None:
        display, session.display = session.display, None
        if display is not None and isValid(display.voice):
            display.voice.cancel_ai_stream(display.grant)
