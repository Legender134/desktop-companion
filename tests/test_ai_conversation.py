from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from threading import Event, Thread, Timer, get_ident
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app_support import _controller
from pack_support import dynamic_manifest, write_manifest
from test_voice_integration import create_app, voice_fixture
from shiyi_desktop_pet._pet_pack_files import _declared_pack_files
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet import llm_provider
from shiyi_desktop_pet.diagnostic_redaction import bind_store_secret, redact_sensitive_text, sanitize_feedback_payload
from shiyi_desktop_pet.ai_conversation import AIConversationService, StreamingTagFilter, _action_tags
from shiyi_desktop_pet.audio_arbitration import SpeechPriority, VoiceArbitrator
from shiyi_desktop_pet.llm_provider import (
    ChatCompletionRequest,
    ChatMessage,
    CompletionFinish,
    LLMProviderError,
    OpenAICompatibleProvider,
    PROVIDER_PRESETS,
    TextDelta,
    validate_base_url,
)
from shiyi_desktop_pet.persona import PetPersonaDefinition, parse_persona, resolve_persona
from shiyi_desktop_pet.secret_store import SessionSecretStore, create_default_secret_store
from test_secret_store import windows_store
from shiyi_desktop_pet.settings import AppSettings, SettingsStore
from shiyi_desktop_pet.voice_controller import VoiceController
from shiyi_desktop_pet.voice_pack import VoiceClipDefinition, VoicePackDefinition
from shiyi_desktop_pet.voice_player import VoicePlayer


_PROMPT_CANARY = "private-prompt-canary-PZ1W8E"
_KEY_CANARY = "private-key-canary-K26T7B"
_REQUEST = ChatCompletionRequest("fixture-model", (ChatMessage("user", _PROMPT_CANARY),))
_DONE = b"data: [DONE]\n\n"


@contextmanager
def _mock_chat_provider(reply):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers.get("Authorization"), body))
            try:
                reply(self)
            except (BrokenPipeError, ConnectionResetError):
                # The client may cancel while the fixture is still writing.
                pass

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join()


def _send_sse(handler, *chunks, pause=0):
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Transfer-Encoding", "chunked")
    handler.end_headers()
    for chunk in chunks:
        _send_chunk(handler, chunk)
        if pause:
            sleep(pause)
    handler.wfile.write(b"0\r\n\r\n")


def _send_chunk(handler, chunk):
    handler.wfile.write(f"{len(chunk):X}\r\n".encode("ascii") + chunk + b"\r\n")
    handler.wfile.flush()


def _delta(text):
    payload = {"choices": [{"index": 0, "delta": {"content": text}}]}
    return b"data: " + json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n\n"


def _provider(base_url, store=None, **kwargs):
    return OpenAICompatibleProvider("custom", base_url, store or SessionSecretStore(), **kwargs)


def test_provider_streams_incremental_utf8_and_keeps_the_configured_base_path():
    message = (
        "\ufeff: connected\r\nid: 1\r\n"
        "data: {\"choices\": [\r\n"
        "data: {\"index\": 1, \"delta\": {\"content\": \"IGNORED\"}},\r\n"
        "data: {\"index\": 0, \"delta\": {\"content\": \"你好\", \"reasoning_content\": \"HIDDEN\"}}]}\r\n\r\n"
        "data: {\"choices\": []}\r\n\r\n"
        "data: {\"choices\": [{\"index\": 0, \"finish_reason\": \"length\"}]}\r\n\r\n"
        "data: [DONE]\r\n\r\n"
    ).encode("utf-8")
    # One byte per HTTP chunk forces the SSE parser to handle UTF-8 characters
    # and both halves of CRLF across chunk boundaries.
    with _mock_chat_provider(lambda handler: _send_sse(handler, *(bytes([byte]) for byte in message))) as (origin, requests):
        store = SessionSecretStore()
        store.set_secret("custom", _KEY_CANARY, origin=origin)
        events = list(_provider(origin + "/compatible-mode/v1/", store).stream(_REQUEST, Event()))

    assert events == [TextDelta("你好"), CompletionFinish("length")]
    assert requests == [(
        "/compatible-mode/v1/chat/completions", f"Bearer {_KEY_CANARY}",
        {"model": "fixture-model", "messages": [{"role": "user", "content": _PROMPT_CANARY}], "stream": True},
    )]


def test_provider_presets_and_url_validation():
    assert set(PROVIDER_PRESETS) == {"openai", "gemini", "deepseek", "qwen", "doubao", "ollama", "lmstudio", "custom"}
    assert PROVIDER_PRESETS["gemini"].base_url == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert PROVIDER_PRESETS["gemini"].requires_api_key is True
    assert validate_base_url("HTTPS://EXAMPLE.COM:443/compatible-mode/v1/") == "https://example.com/compatible-mode/v1"
    assert validate_base_url("http://[0:0:0:0:0:0:0:1]:11434/v1") == "http://[::1]:11434/v1"
    assert validate_base_url("http://localhost:1234/v1") == "http://localhost:1234/v1"


def test_provider_uses_system_http_proxy_tunnel_for_remote_https_only(monkeypatch):
    calls: list[tuple[str, object]] = []

    class _FakeSocket:
        def settimeout(self, _value):
            pass

        def shutdown(self, _how):
            pass

    class _FakeResponse:
        status = 200
        length = 0

        class headers:
            @staticmethod
            def get_content_type():
                return "text/event-stream"

        def __init__(self):
            self._chunks = iter([_DONE])

        def read1(self, _size):
            return next(self._chunks, b"")

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    class _FakeHTTPSConnection:
        def __init__(self, host, port=None, timeout=None):
            calls.append(("init", (host, port)))
            self.sock = _FakeSocket()

        def set_tunnel(self, host, port=None, headers=None):
            calls.append(("tunnel", (host, port, headers)))

        def set_debuglevel(self, level):
            calls.append(("debug", level))

        def connect(self):
            calls.append(("connect", True))

        def request(self, method, path, body, headers):
            calls.append(("request", (method, path, headers.get("Authorization"))))

        def getresponse(self):
            return _FakeResponse()

        def close(self):
            calls.append(("close", True))

    monkeypatch.setattr(llm_provider, "HTTPSConnection", _FakeHTTPSConnection)
    monkeypatch.setattr(llm_provider, "getproxies", lambda: {"https": "http://127.0.0.1:7897"})
    monkeypatch.setattr(llm_provider, "proxy_bypass", lambda _host: False)

    store = SessionSecretStore()
    store.set_secret("gemini", _KEY_CANARY, origin="https://generativelanguage.googleapis.com")
    provider = OpenAICompatibleProvider(
        "gemini", "https://generativelanguage.googleapis.com/v1beta/openai", store
    )
    assert list(provider.stream(_REQUEST, Event())) == [CompletionFinish()]
    assert ("init", ("127.0.0.1", 7897)) in calls
    assert ("tunnel", ("generativelanguage.googleapis.com", 443, None)) in calls
    assert ("request", ("POST", "/v1beta/openai/chat/completions", f"Bearer {_KEY_CANARY}")) in calls

    # proxy_bypass should force direct connection
    calls.clear()
    monkeypatch.setattr(llm_provider, "proxy_bypass", lambda _host: True)
    assert list(provider.stream(_REQUEST, Event())) == [CompletionFinish()]
    assert ("init", ("generativelanguage.googleapis.com", None)) in calls
    assert not any(kind == "tunnel" for kind, _ in calls)

    # Loopback targets must never resolve a system proxy
    monkeypatch.setattr(llm_provider, "proxy_bypass", lambda _host: False)
    assert llm_provider._resolve_https_proxy("localhost") is None
    assert llm_provider._resolve_https_proxy("127.0.0.1") is None
    assert llm_provider._resolve_https_proxy("::1") is None


def test_network_request_uses_dpapi_key_only_at_bound_origin(windows_store, monkeypatch, capsys):
    monkeypatch.setattr(llm_provider.HTTPConnection, "debuglevel", 1)
    reply = lambda handler: _send_sse(handler, _DONE)
    with _mock_chat_provider(reply) as (origin, bound), _mock_chat_provider(reply) as (other, unbound):
        windows_store.set_secret("example", _KEY_CANARY, origin=origin)
        for base in (origin, other):
            provider = OpenAICompatibleProvider("example", base + "/api/v3", windows_store)
            assert list(provider.stream(_REQUEST, Event())) == [CompletionFinish()]
        assert bound[0][:2] == ("/api/v3/chat/completions", "Bearer " + _KEY_CANARY)
        assert unbound[0][:2] == ("/api/v3/chat/completions", None)
    wire_trace = capsys.readouterr()
    assert _KEY_CANARY not in wire_trace.out + wire_trace.err
    assert _PROMPT_CANARY not in wire_trace.out + wire_trace.err


@pytest.mark.parametrize("base_url", [
    "http://example.com/v1",
    "http://192.168.1.2/v1",
    "https://user:secret@example.com/v1",
    "https://example.com/v1?",
    "https://example.com/v1?api_key=secret",
    "https://example.com/v1#section",
    "https://example.com//other-host/path",
    "https://example.com/v1\n",
])
def test_provider_rejects_insecure_base_urls(base_url):
    with pytest.raises(LLMProviderError) as failure:
        _provider(base_url)
    assert failure.value.code == "invalid_config"


def test_provider_rejects_redirect_and_only_uses_credentials_for_the_bound_origin():
    def redirect(handler):
        handler.send_response(307)
        handler.send_header("Location", target_origin + "/elsewhere")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    with _mock_chat_provider(lambda handler: _send_sse(handler, _DONE)) as (target_origin, target_requests):
        with _mock_chat_provider(redirect) as (origin, requests):
            store = SessionSecretStore()
            store.set_secret("custom", _KEY_CANARY, origin=origin)
            with pytest.raises(LLMProviderError) as failure:
                list(_provider(origin, store).stream(_REQUEST, Event()))
            assert failure.value.code == "redirect"
            assert failure.value.status_code == 307
            assert requests[0][1] == f"Bearer {_KEY_CANARY}"
        assert not target_requests
        assert list(_provider(target_origin, store).stream(_REQUEST, Event())) == [CompletionFinish()]
        assert target_requests[0][1] is None


@pytest.mark.parametrize("reply_kind, code", [("http", "http_status"), ("stream", "provider_error"), ("bad_event", "invalid_response")])
def test_provider_errors_and_logged_traceback_never_expose_canaries(reply_kind, code, caplog):
    echoed_input = f"{_PROMPT_CANARY} {_KEY_CANARY}"

    def reply(handler):
        if reply_kind == "http":
            body = echoed_input.encode("ascii")
            handler.send_response(401, echoed_input)
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
        elif reply_kind == "stream":
            event = "data: " + json.dumps({"error": {"message": echoed_input}}) + "\r\n\r\n"
            _send_sse(handler, _delta("部分回复"), event.encode("ascii"))
        else:
            _send_sse(handler, ("data: !!" + echoed_input + "\n\n").encode("ascii"))

    seen = []
    with _mock_chat_provider(reply) as (origin, requests):
        store = SessionSecretStore()
        store.set_secret("custom", _KEY_CANARY, origin=origin)
        try:
            for event in _provider(origin, store).stream(_REQUEST, Event()):
                seen.append(event)
        except LLMProviderError as error:
            logging.getLogger(__name__).exception("Chat failed with %s", error.code)
            assert error.code == code
            assert error.status_code == (401 if reply_kind == "http" else None)
            assert _PROMPT_CANARY not in repr(error)
            assert _KEY_CANARY not in repr(error)
        else:
            pytest.fail("Expected a controlled provider failure")

    assert len(requests) == 1
    assert seen == ([TextDelta("部分回复")] if reply_kind == "stream" else [])
    assert _PROMPT_CANARY not in caplog.text
    assert _KEY_CANARY not in caplog.text
    assert _PROMPT_CANARY not in repr(_REQUEST)
    assert _PROMPT_CANARY not in repr(_REQUEST.messages[0])


@pytest.mark.parametrize("chunks, limits, code", [
    ((b"data: " + b"x" * 128,), {"max_event_bytes": 64}, "event_too_large"),
    ((_delta("你好"), _DONE), {"max_answer_bytes": 5}, "response_too_large"),
    ((b": comment\n\n" * 10, _DONE), {"max_stream_bytes": 90}, "response_too_large"),
    ((_delta("未完成"),), {}, "incomplete_response"),
    ((b"data: \xff\n\n",), {}, "invalid_response"),
    ((b"event: error\n\n",), {}, "provider_error"),
])
def test_provider_rejects_invalid_incomplete_or_over_budget_streams(chunks, limits, code):
    with _mock_chat_provider(lambda handler: _send_sse(handler, *chunks)) as (origin, _):
        with pytest.raises(LLMProviderError) as failure:
            list(_provider(origin, **limits).stream(_REQUEST, Event()))
    assert failure.value.code == code


def test_provider_read_idle_timeout_stops_an_open_stream():
    release = Event()

    def reply(handler):
        _send_sse(handler, _delta("开始"), pause=0.2)
        release.wait(1)

    with _mock_chat_provider(reply) as (origin, _):
        stream = _provider(origin, read_timeout=0.1).stream(_REQUEST, Event())
        try:
            assert next(stream) == TextDelta("开始")
            with pytest.raises(LLMProviderError) as failure:
                next(stream)
            assert failure.value.code == "read_timeout"
        finally:
            release.set()


def test_provider_total_timeout_is_not_reset_by_heartbeat_bytes():
    with _mock_chat_provider(lambda handler: _send_sse(handler, *(b": ping\n\n",) * 40, pause=0.03)) as (origin, _):
        start = monotonic()
        with pytest.raises(LLMProviderError) as failure:
            list(_provider(origin, read_timeout=0.4, total_timeout=0.25).stream(_REQUEST, Event()))
        assert monotonic() - start < 1
    assert failure.value.code == "total_timeout"


def test_provider_cancel_interrupts_wait_for_response_headers():
    cancelled = Event()
    closed = Event()

    def reply(handler):
        handler.connection.settimeout(1)
        timer = Timer(0.05, cancelled.set)
        timer.start()
        try:
            if not handler.connection.recv(1):
                closed.set()
        finally:
            timer.cancel()

    with _mock_chat_provider(reply) as (origin, _):
        start = monotonic()
        events = list(_provider(origin, read_timeout=3).stream(_REQUEST, cancelled))
        assert monotonic() - start < 0.75
        assert closed.wait(0.5)
    assert events == []


def test_provider_cancel_before_request_does_not_contact_network():
    cancelled = Event()
    cancelled.set()
    with _mock_chat_provider(lambda handler: _send_sse(handler, _DONE)) as (origin, requests):
        assert list(_provider(origin).stream(_REQUEST, cancelled)) == []
        assert requests == []


def test_provider_connection_timeout_does_not_send_after_a_late_connect(monkeypatch):
    release = Event()
    closed = Event()

    class DelayedConnection(llm_provider.HTTPConnection):
        def connect(self):
            release.wait(1)
            super().connect()

        def close(self):
            super().close()
            closed.set()

    monkeypatch.setattr(llm_provider, "HTTPConnection", DelayedConnection)
    with _mock_chat_provider(lambda handler: _send_sse(handler, _DONE)) as (origin, requests):
        try:
            with pytest.raises(LLMProviderError) as failure:
                list(_provider(origin, connect_timeout=0.1, total_timeout=2).stream(_REQUEST, Event()))
            assert failure.value.code == "connect_timeout"
            assert not closed.is_set()
        finally:
            release.set()
        assert closed.wait(1)
        assert requests == []


def test_provider_stream_budget_stops_at_done_even_in_a_coalesced_transport_chunk():
    with _mock_chat_provider(lambda handler: _send_sse(handler, _DONE + b"x" * 100)) as (origin, _):
        provider = _provider(origin, max_stream_bytes=len(_DONE))
        assert list(provider.stream(_REQUEST, Event())) == [CompletionFinish()]


def test_provider_eof_fallback_requires_a_complete_http_body():
    finish = b'data: {"choices": [{"index": 0, "finish_reason": "stop"}]}\n\n'

    def reply(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Content-Length", str(len(finish) + 10))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(finish)

    with _mock_chat_provider(reply) as (origin, _):
        with pytest.raises(LLMProviderError) as failure:
            list(_provider(origin).stream(_REQUEST, Event()))
    assert failure.value.code == "incomplete_response"


def test_streaming_tags_never_leak_partial_or_oversized_control_sequences():
    filter_ = StreamingTagFilter(actions={"wave": "waving"}, moods={"happy": "greeting"})
    response = (
        "你好[普通文字]，[action:unknown]今天[mood:happy]见到你真好"
        "[action:wave][ACTION:" + "x" * 300 + "][mood:unfinished"
    )
    assert "".join(filter_.feed(char) for char in response) == "你好[普通文字]，今天见到你真好"
    assert filter_.finish() == "greeting"
    assert StreamingTagFilter().feed("a[[action:wave]b") == "a[b"


@pytest.fixture
def chat_service(qapp):
    services = []

    def create(stream):
        state = SimpleNamespace(
            settings=AppSettings(
                ai_enabled=True, ai_provider_id="ollama",
                ai_base_url="http://localhost:11434/v1", ai_model="fixture-model",
            ),
            targets={},
        )
        state.service = AIConversationService(
            settings_supplier=lambda: state.settings, provider_factory=lambda *_: SimpleNamespace(stream=stream),
            resolve_persona=lambda _: PetPersonaDefinition(
                "十一", mood_actions={"happy": "waving"}, action_hints={"wave": "waving"},
            ),
            lookup_instance=state.targets.get,
        )
        services.append(state.service)
        return state

    yield create
    for service in services:
        service.shutdown()


def _chat_target(arb):
    target = SimpleNamespace(
        pet_id="shiyi", generation=0, stable_form_id="idle",
        chat_action_ids=lambda: ("waving", "review"), play_chat_action=Mock(),
    )
    target.is_stale = lambda generation: generation != target.generation
    target.bubble = Mock()
    target.start_speaking = Mock()
    target.voice = VoiceController(
        arbitrator=arb, instance_id="main", generation=lambda: target.generation,
        bubble=target.bubble, start_speaking=target.start_speaking,
    )
    return target


def test_chat_filters_and_coalesces_on_gui_thread_and_applies_one_action(chat_service, qtbot):
    send_tail = Event()

    def stream(request, cancelled):
        yield TextDelta("你好[ac")
        if send_tail.wait(2):
            yield TextDelta("tion:unsupported]！[mood:ha")
            yield TextDelta("ppy][action:review]")
            yield CompletionFinish()

    state = chat_service(stream)
    target = state.targets["main"] = _chat_target(VoiceArbitrator(player=Mock(spec=VoicePlayer)))
    changes = []
    state.service.changed.connect(lambda pet_id: changes.append(get_ident()))
    assert state.service.submit("shiyi", "你好", instance_id="main")
    try:
        qtbot.waitUntil(lambda: state.service.snapshot("shiyi").partial_text == "你好")
        target.bubble.update_stream.assert_called_once_with("你好")
        target.play_chat_action.assert_not_called()
    finally:
        send_tail.set()
    qtbot.waitUntil(lambda: not state.service.snapshot("shiyi").busy)
    assert state.service.snapshot("shiyi").messages[-1].content == "你好！"
    target.bubble.end_stream.assert_called_once_with("你好！")
    target.play_chat_action.assert_called_once_with("waving")
    target.start_speaking.assert_not_called()
    assert changes and set(changes) == {get_ident()}


def test_active_chat_preempts_automatic_voice_and_manual_voice_takes_bubble(chat_service, qtbot, tmp_path):
    send_tail = Event()

    def stream(request, cancelled):
        yield TextDelta("聊天开始")
        if send_tail.wait(2):
            yield TextDelta("，聊天结束。")
            yield CompletionFinish()

    player = Mock(spec=VoicePlayer)
    player.play.return_value = 1
    arb = VoiceArbitrator(player=player)
    state = chat_service(stream)
    target = state.targets["main"] = _chat_target(arb)
    clip = VoiceClipDefinition("greeting", tmp_path / "voice_greeting.wav", "录音", "greeting", 1000)
    pack = VoicePackDefinition(tmp_path / "voice.json", (clip,), cooldown_ms=0)
    assert target.voice.speak(pack, form_id="idle", autoplay=True)
    assert arb.active_audio
    assert state.service.submit("shiyi", "开始聊天", instance_id="main")
    assert arb.active_grant.priority is SpeechPriority.USER_CHAT
    assert not arb.active_audio and player.play.call_count == 1
    player.release_media.assert_called_once()
    try:
        qtbot.waitUntil(lambda: state.service.snapshot("shiyi").partial_text == "聊天开始")
        assert target.voice.speak(pack, form_id="idle")
        assert arb.active_grant.priority is SpeechPriority.EXPLICIT and arb.active_audio
    finally:
        send_tail.set()
    qtbot.waitUntil(lambda: not state.service.snapshot("shiyi").busy)
    assert state.service.snapshot("shiyi").messages[-1].content == "聊天开始，聊天结束。"
    target.bubble.end_stream.assert_not_called()
    assert arb.active_grant.priority is SpeechPriority.EXPLICIT
    assert state.service.submit("shiyi", "再次聊天", instance_id="main")
    qtbot.waitUntil(lambda: not state.service.snapshot("shiyi").busy)
    target.bubble.begin_stream.assert_called_once()
    assert arb.active_grant.priority is SpeechPriority.EXPLICIT


def test_cancel_ignores_late_reply_and_sends_only_complete_history(chat_service, qtbot):
    release_stale = Event()
    stale_finished = Event()
    requests = []

    def stream(request, cancelled):
        requests.append(request)
        if request.messages[-1].content == "请取消":
            try:
                yield TextDelta("未完成[ac")
                release_stale.wait(2)
                yield TextDelta("tion:wave]")
                yield CompletionFinish()
            finally:
                stale_finished.set()
        else:
            yield TextDelta("完成")
            yield CompletionFinish()

    state = chat_service(stream)
    service = state.service
    assert service.submit("shiyi", "第一轮")
    qtbot.waitUntil(lambda: not service.snapshot("shiyi").busy)
    assert service.submit("shiyi", "请取消")
    try:
        qtbot.waitUntil(lambda: service.snapshot("shiyi").partial_text == "未完成")
        service.cancel("shiyi")
        incomplete = service.snapshot("shiyi").incomplete
        assert (incomplete.user_text, incomplete.assistant_text, incomplete.reason) == ("请取消", "未完成", "cancelled")
        assert service.submit("shiyi", "新一轮")
        qtbot.waitUntil(lambda: not service.snapshot("shiyi").busy)
    finally:
        release_stale.set()
    assert stale_finished.wait(2)
    assert [(m.role, m.content) for m in requests[-1].messages[1:]] == [
        ("user", "第一轮"), ("assistant", "完成"), ("user", "新一轮"),
    ]
    assert [m.content for m in service.snapshot("shiyi").messages] == ["第一轮", "完成", "新一轮", "完成"]
    service.clear_history("shiyi")
    assert not service.snapshot("shiyi").messages


def test_form_change_ignores_visual_tag_and_replaced_instance_discards_reply(chat_service, qtbot):
    send_tail = Event()

    def stream(request, cancelled):
        yield TextDelta("你好")
        if send_tail.wait(2):
            yield TextDelta("。[action:wave]")
            yield CompletionFinish()

    state = chat_service(stream)
    arb = VoiceArbitrator(player=Mock(spec=VoicePlayer))
    service = state.service
    first = state.targets["main"] = _chat_target(arb)
    assert service.submit("shiyi", "切换形态", instance_id="main")
    try:
        qtbot.waitUntil(lambda: service.snapshot("shiyi").partial_text == "你好")
        first.stable_form_id = "alternate"
    finally:
        send_tail.set()
    qtbot.waitUntil(lambda: not service.snapshot("shiyi").busy)
    first.play_chat_action.assert_not_called()
    assert service.snapshot("shiyi").messages[-1].content == "你好。"

    send_tail.clear()
    assert service.submit("shiyi", "重新打开", instance_id="main")
    try:
        qtbot.waitUntil(lambda: service.snapshot("shiyi").partial_text == "你好")
        second = state.targets["main"] = _chat_target(arb)
    finally:
        send_tail.set()
    qtbot.waitUntil(lambda: not service.snapshot("shiyi").busy)
    assert [m.content for m in service.snapshot("shiyi").messages] == ["切换形态", "你好。"]
    assert service.snapshot("shiyi").incomplete.reason == "cancelled"
    second.bubble.begin_stream.assert_not_called()
    second.play_chat_action.assert_not_called()


@pytest.mark.parametrize(("field", "new_value"), [("generation", 1), ("pet_id", "songyu")])
def test_same_instance_with_changed_identity_cannot_apply_old_action(chat_service, qtbot, field, new_value):
    finish = Event()

    def stream(_request, _cancelled):
        yield TextDelta("你好")
        if finish.wait(2):
            yield TextDelta("[action:waving]")
            yield CompletionFinish()

    state = chat_service(stream)
    target = state.targets["main"] = _chat_target(VoiceArbitrator(player=Mock(spec=VoicePlayer)))
    assert state.service.submit("shiyi", "你好", instance_id="main")
    try:
        qtbot.waitUntil(lambda: state.service.snapshot("shiyi").partial_text == "你好")
        setattr(target, field, new_value)
    finally:
        finish.set()
    qtbot.waitUntil(lambda: not state.service.snapshot("shiyi").busy)
    target.play_chat_action.assert_not_called()


def test_history_scopes_and_limits_and_safe_provider_error(chat_service, qtbot):
    requests = []

    def stream(request, cancelled):
        requests.append(request)
        yield TextDelta("回复" + "甲" * 4000 + "[action:waving]")
        if request.messages[-1].content == "失败":
            raise LLMProviderError("read_timeout")
        yield CompletionFinish()

    state = chat_service(stream)
    service = state.service
    for i in range(4):
        assert service.submit("shiyi", str(i))
        qtbot.waitUntil(lambda: not service.snapshot("shiyi").busy)
    assert [m.content for m in service.snapshot("shiyi").messages[::2]] == ["2", "3"]
    assert "action:" not in service.snapshot("shiyi").messages[-1].content
    assert service.submit("songyu", "另一个宠物")
    qtbot.waitUntil(lambda: not service.snapshot("songyu").busy)
    assert len(requests[-1].messages) == 2
    first_config = state.settings
    state.settings = replace(first_config, ai_model="different-model")
    service.configuration_changed()
    assert not service.snapshot("shiyi").messages
    assert service.submit("shiyi", "失败")
    qtbot.waitUntil(lambda: not service.snapshot("shiyi").busy)
    failed = service.snapshot("shiyi")
    assert not failed.messages
    assert len(failed.incomplete.assistant_text) == 4002 and failed.error_code == "read_timeout"
    state.settings = first_config
    service.configuration_changed()
    assert [m.content for m in service.snapshot("shiyi").messages[::2]] == ["2", "3"]


def test_pack_persona_inventory_precedence_and_settings_roundtrip(tmp_path):
    directory = write_manifest(tmp_path, dynamic_manifest("shiyi"))
    path = directory / "persona.json"
    path.write_text(json.dumps({"name": "包角色", "style": "俏皮", "moodActions": {"happy": "hello"}}),
                    encoding="utf-8")
    pet = PetRegistry._load_definition(directory, is_bundled=False)
    assert path in _declared_pack_files(pet)
    assert pet.persona.mood_actions["happy"] == "hello"
    with pytest.raises(TypeError):
        pet.persona.mood_actions["happy"] = "rest"
    override = PetPersonaDefinition("自定义", background="甲\n乙")
    settings = AppSettings(ai_enabled=True, ai_provider_id="custom", ai_base_url="http://127.0.0.1:8080-prefix",
                           ai_model="someModel", ai_persona_overrides={"shiyi": override})
    store = SettingsStore(tmp_path / "settings.ini")
    with pytest.raises(ValueError):
        store.save(settings)
    store.save(replace(settings, ai_base_url="http://127.0.0.1:8080/compatible-mode/v1"))
    loaded = store.load()
    assert loaded.ai_enabled and loaded.ai_model == "someModel"
    assert loaded.ai_provider_id == "custom" and loaded.ai_base_url.endswith("/compatible-mode/v1")
    assert resolve_persona("shiyi", "", pet.persona, loaded.ai_persona_overrides) == override
    assert resolve_persona("shiyi", "", pet.persona, {}) == pet.persona
    assert resolve_persona("shiyi", "", None, {}).name == "十一"
    assert resolve_persona("legacy", "Pet https://example.org", None, {}).name == "桌面灵伴"


@pytest.mark.parametrize("fields", [
    {"endpoint": "https://example.com"}, {"tools": []}, {"localPath": "path"}, {"apiKey": "opaque"},
    {"name": "a" * 65}, {"style": "a" * 513}, {"background": "a" * 2049}, {"greeting": "a" * 257},
    {"actionHints": {"wave": "missing"}}, {"moodActions": {"happy": "../walk"}},
    {"background": "/home/user/private"}, {"greeting": "../relative/file"},
])
def test_invalid_persona_fields(fields):
    with pytest.raises(ValueError):
        parse_persona({"name": "Pet", **fields}, {"hello"})


@pytest.mark.parametrize("pet_id", ["songyu", "ziling"])
def test_chat_candidates_exclude_movement_and_form_phases(qapp, pet_id):
    app, *_ = _controller(qapp, settings=AppSettings(pet_id=pet_id, sound_enabled=False))
    try:
        pet = app.primary_instance
        declared = pet.catalog.interaction_actions_for(pet.stable_form_id)
        assert {"takeoffRight", "landLeft"} <= set(declared)
        candidates = pet.chat_action_ids()
        assert candidates == {
            "songyu": ("blowTea", "talismanProbe", "jadeScroll", "gentleSmile"),
            "ziling": ("salute", "veilTouch", "pipaCast", "bellAndOrbs", "dualOrbs"),
        }[pet_id]
        assert all(item not in candidates for item in pet.definition.auxiliary_action_ids)
    finally:
        app.shutdown()


def test_persona_accepts_other_form_actions_without_a_summoned_pet(qapp, monkeypatch):
    app, store, *_ = _controller(qapp, settings=AppSettings(
        active_instances=(), form_switch_mode="instant", sound_enabled=False, voice_enabled=False,
    ))
    try:
        assert not app.instances
        persona = PetPersonaDefinition("宋玉", action_hints={"play": "guzhengPlay"})
        app.save_ai_persona("songyu", persona)
        assert not app.instances
        assert store.saved[-1].ai_persona_overrides["songyu"] == persona

        saved = list(store.saved)
        for action in ("moveRight", "guzhengIdle", "takeoffLeft", "landRight", "summonGuzheng", "dismissGuzheng"):
            with pytest.raises(ValueError, match="unknown action"):
                app.save_ai_persona("songyu", PetPersonaDefinition("宋玉", action_hints={"invalid": action}))
        assert store.saved == saved

        pet = app.add_instance_for_testing("song", pet_id="songyu")
        assert "play" not in _action_tags(persona, pet.chat_action_ids())[0]
        pet._request_form("guzheng")
        assert _action_tags(persona, pet.chat_action_ids())[0]["play"] == "guzhengPlay"
        monkeypatch.setattr(pet.music, "ensure_playing_for_action", Mock())
        monkeypatch.setattr(pet, "_speak", Mock())
        pet.play_chat_action("guzhengPlay")
        assert pet.current_action == "guzhengPlay" and pet._sfx_handle is None
        pet.music.ensure_playing_for_action.assert_not_called()
        pet._speak.assert_not_called()
    finally:
        app.shutdown()


def test_saving_conflicting_alias_is_rejected_but_existing_persona_remains_readable(qapp):
    stored = parse_persona({"name": "十一", "actionHints": {"waving": "review"}})
    app, store, *_ = _controller(qapp, settings=AppSettings(ai_persona_overrides={"shiyi": stored}))
    try:
        assert app.ai_persona("shiyi") == stored
        assert _action_tags(stored, app.primary_instance.chat_action_ids())[0]["waving"] == "waving"
        saved = list(store.saved)
        with pytest.raises(ValueError, match="alias conflicts"):
            app.save_ai_persona("shiyi", stored)
        assert store.saved == saved
        assert app.ai_persona("shiyi") == stored

        same_target = PetPersonaDefinition("十一", action_hints={"waving": "waving"})
        app.save_ai_persona("shiyi", same_target)
        assert app.ai_persona("shiyi") == same_target
    finally:
        app.shutdown()


def test_persona_cannot_point_at_a_reserved_speaking_action(create_app, tmp_path):
    voice_fixture(tmp_path)
    app, _, store = create_app(PetRegistry(tmp_path, None))
    pet = app.primary_instance
    saved = list(store.saved)
    for action in ("talkGentle", "talkAlert", "talkPlayful"):
        assert action not in pet.chat_action_ids()
        with pytest.raises(ValueError, match="unknown action"):
            app.save_ai_persona("speaker", PetPersonaDefinition("角色", mood_actions={"happy": action}))
    assert store.saved == saved


def test_provider_settings_never_persist_credentials(tmp_path):
    settings_file = tmp_path / "settings.ini"
    store = SettingsStore(settings_file)
    store.save(AppSettings())
    before = settings_file.read_bytes()
    secrets = SessionSecretStore()
    canary = "private-test-credential-91fd"
    secrets.set_secret("custom", canary, origin="https://example.org")
    for changed in ({"ai_model": canary}, {"ai_base_url": f"https://example.org/{canary}"},
                    {"ai_base_url": "https://example.org/v1?token=other"}):
        with pytest.raises(ValueError) as err:
            store.save(replace(AppSettings(), **changed))
        assert canary not in str(err.value)
    assert settings_file.read_bytes() == before


def test_restart_redacts_stored_opaque_key_before_opening_chat(windows_store, tmp_path):
    directory = tmp_path / "secrets"
    windows_store.set_secret("example", _KEY_CANARY, origin="https://example.org")
    record, = directory.iterdir()
    bind_store_secret(record, None)  # Simulate a new process with an empty redaction registry.
    (directory / ("0" * 64 + ".json")).write_text("{", encoding="utf-8")
    create_default_secret_store(directory)
    assert _KEY_CANARY not in redact_sensitive_text("message " + _KEY_CANARY)
    assert _KEY_CANARY not in sanitize_feedback_payload({"content": _KEY_CANARY})["content"]


def test_local_sse_chat_plays_one_silent_mapped_action(tmp_path, create_app, qtbot, monkeypatch):
    directory = voice_fixture(tmp_path, talking=False)
    manifest_path = directory / "pet.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["actions"]["hello"]["audio"] = "audio_hello.wav"
    (directory / "audio_hello.wav").write_bytes((directory / "voice_line.wav").read_bytes())
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "persona.json").write_text(
        json.dumps({"name": "灵伴", "moodActions": {"happy": "hello"}}), encoding="utf-8",
    )
    app, player, _ = create_app(PetRegistry(tmp_path, None), voice_autoplay_enabled=False,
                                autonomous_actions_enabled=False)
    pet = app.primary_instance
    assert "hello" in pet.chat_action_ids() and "rest" not in pet.chat_action_ids()
    monkeypatch.setattr(pet, "_start_when_ready", lambda action, owner, callback, **kwargs: callback())
    monkeypatch.setattr(app.music, "ensure_playing_for_action", lambda *a, **kw: pytest.fail("chat started music"))
    app.secret_store = SessionSecretStore()
    chunks = [_delta(part) for part in ("你[action:walkRight]", "[mo", "od:hap", "py]好", "[action:manualShowcase]")]
    with _mock_chat_provider(lambda handler: _send_sse(handler, *chunks, _DONE)) as (origin, requests):
        app.save_ai_settings(ai_enabled=True, ai_provider_id="custom", ai_base_url=origin, ai_model="fixture")
        assert app.ai_conversation.submit("speaker", "打个招呼", instance_id=pet.instance_id)
        qtbot.waitUntil(lambda: not app.ai_conversation.snapshot("speaker").busy)
        assert requests[0][0] == "/chat/completions"
    assert app.ai_conversation.snapshot("speaker").messages[-1].content == "你好"
    assert pet.timeline.action == "hello" and pet._sfx_handle is None
    assert not app.music._ducked and player.play.call_count == 0
