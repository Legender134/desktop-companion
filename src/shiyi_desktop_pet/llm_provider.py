"""Provider contracts and the OpenAI-compatible chat stream transport."""

from __future__ import annotations

import base64
import codecs
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPResponse, HTTPSConnection as _HTTPSConnection, IncompleteRead
import ipaddress
import json
import logging
import math
from queue import Empty, Full, Queue
import re
import socket
from threading import BoundedSemaphore, Event, Lock, Thread
from time import monotonic
from types import MappingProxyType
from typing import Protocol
from urllib.parse import unquote, urlsplit
from urllib.request import getproxies, proxy_bypass

from .secret_store import SecretStore, SecretStoreError, normalize_origin


@dataclass(frozen=True, slots=True, repr=False)
class ChatMessage:
    role: str
    content: str


@dataclass(frozen=True, slots=True, repr=False)
class ChatCompletionRequest:
    model: str
    messages: tuple[ChatMessage, ...]


@dataclass(frozen=True, slots=True, repr=False)
class TextDelta:
    text: str


@dataclass(frozen=True, slots=True)
class CompletionFinish:
    reason: str = "stop"


_ERROR_MESSAGES = {
    "invalid_config": "Invalid chat provider configuration.",
    "invalid_request": "Invalid chat request.",
    "credentials": "The chat provider credential is missing or unavailable.",
    "connect_timeout": "The chat provider connection timed out.",
    "read_timeout": "The chat provider stopped responding.",
    "total_timeout": "The chat request timed out.",
    "transport": "Could not communicate with the chat provider.",
    "redirect": "The chat provider attempted a redirect.",
    "http_status": "The chat provider rejected the request.",
    "invalid_response": "The chat provider returned an invalid stream.",
    "provider_error": "The chat provider reported a stream error.",
    "event_too_large": "A chat stream event exceeded the size limit.",
    "response_too_large": "The chat response exceeded the size limit.",
    "incomplete_response": "The chat provider ended the stream before completing its response.",
}


class LLMProviderError(RuntimeError):
    """A controlled provider failure suitable for UI and diagnostics."""

    def __init__(self, code: str, *, status_code: int | None = None) -> None:
        self.code = code if code in _ERROR_MESSAGES else "transport"
        self.status_code = status_code if type(status_code) is int and 100 <= status_code <= 599 else None
        super().__init__(_ERROR_MESSAGES[self.code])


class LLMProvider(Protocol):
    def stream(
        self, request: ChatCompletionRequest, cancel_event: Event
    ) -> Iterator[TextDelta | CompletionFinish]: ...


_EXIT_GRACE_SECONDS = 1.0
# Four live conversation permits plus room for one wave of uninterruptible
# cancelled OS calls. Never start unbounded replacement threads.
_TRANSPORT_THREADS = BoundedSemaphore(8)
_LOGGER = logging.getLogger(__name__)


class ChatCancellation(Event):
    """A request's cancellation signal and the worker that owns its transport."""

    transport: Thread | None = None
    transfer: _Transfer | None = None

    def set(self) -> None:
        super().set()
        transfer = self.transfer
        if transfer is not None:
            transfer.stop()

    def wait_for_transport_exit(self) -> None:
        if self.transport is not None:
            self.transport.join(_EXIT_GRACE_SECONDS)
            if self.transport.is_alive():
                _LOGGER.warning("Cancelled chat transport still exiting after grace period")


class TTSAdapter(Protocol):
    def synthesize(self, text: str, cancel_event: Event) -> bytes: ...


@dataclass(frozen=True, slots=True)
class ProviderPreset:
    provider_id: str
    label: str
    base_url: str
    requires_api_key: bool


PROVIDER_PRESETS = MappingProxyType({
    preset.provider_id: preset for preset in (
        ProviderPreset("openai", "OpenAI", "https://api.openai.com/v1", True),
        ProviderPreset("gemini", "Gemini (OpenAI 兼容)", "https://generativelanguage.googleapis.com/v1beta/openai", True),
        ProviderPreset("deepseek", "DeepSeek", "https://api.deepseek.com", True),
        ProviderPreset("qwen", "Qwen / DashScope", "https://dashscope.aliyuncs.com/compatible-mode/v1", True),
        ProviderPreset("doubao", "Doubao / Ark", "https://ark.cn-beijing.volces.com/api/v3", True),
        ProviderPreset("ollama", "Ollama", "http://localhost:11434/v1", False),
        ProviderPreset("lmstudio", "LM Studio", "http://localhost:1234/v1", False),
        ProviderPreset("custom", "OpenAI Compatible", "", False),
    )
})

_PROVIDER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_BASE_PATH = re.compile(r"(?:[A-Za-z0-9/_.~!$&'()*+,;=:@-]|%[0-9A-Fa-f]{2})*")
_LINE_BREAK = re.compile(rb"[\r\n]")
_FINISH_REASONS = {"stop", "length", "content_filter", "tool_calls", "function_call", "insufficient_system_resource"}
_POLL_INTERVAL = 0.05


def _resolve_https_proxy(
    target_host: str, transfer: _Transfer | None = None,
) -> tuple[str, int, dict[str, str] | None] | None:
    """Resolve an HTTP CONNECT proxy for non-loopback HTTPS targets via system/env proxy settings."""
    if not target_host or target_host == "localhost" or _is_loopback(target_host):
        return None
    try:
        if proxy_bypass(target_host):
            return None
        if transfer is not None:
            transfer.remaining()
        proxies = getproxies()
    except LLMProviderError:
        raise
    except Exception:
        return None
    raw_proxy = (proxies.get("https") or proxies.get("http") or "").strip()
    if not raw_proxy:
        return None
    if "://" not in raw_proxy:
        raw_proxy = "http://" + raw_proxy
    try:
        parsed = urlsplit(raw_proxy)
        if parsed.scheme.lower() != "http" or not parsed.hostname:
            return None
        port = parsed.port or 80
        if not 1 <= port <= 65535:
            return None
    except ValueError:
        return None
    tunnel_headers: dict[str, str] | None = None
    if parsed.username is not None:
        user = unquote(parsed.username)
        password = unquote(parsed.password or "")
        token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        tunnel_headers = {"Proxy-Authorization": f"Basic {token}"}
    return parsed.hostname, port, tunnel_headers


def _is_loopback(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped.is_loopback
    return address.is_loopback


def valid_bearer_key(value: object) -> bool:
    return isinstance(value, str) and bool(value) and all(33 <= ord(char) <= 126 for char in value)


def validate_base_url(base_url: str) -> str:
    """Canonicalize the origin and retain the provider-specific path prefix."""
    try:
        origin = normalize_origin(base_url)
        parsed = urlsplit(base_url)
        host = parsed.hostname or ""
        if parsed.scheme == "http" and host != "localhost" and not _is_loopback(host):
            raise ValueError
        if parsed.path.startswith("//") or not _BASE_PATH.fullmatch(parsed.path):
            raise ValueError
    except (SecretStoreError, ValueError):
        raise LLMProviderError("invalid_config") from None
    return origin + parsed.path.rstrip("/")


@dataclass(frozen=True, slots=True)
class _Failure:
    code: str
    status_code: int | None = None


class _Transfer:
    def __init__(self, cancel_event: Event, deadline: float, connect_deadline: float) -> None:
        self.events: Queue[TextDelta | CompletionFinish | _Failure] = Queue(maxsize=16)
        self.connected = Event()
        self.deadline = deadline
        self.connect_deadline = connect_deadline
        self._cancel_event = cancel_event
        self._stopped = Event()
        self._lock = Lock()
        self._socket: socket.socket | None = None

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set() or self._stopped.is_set()

    def remaining(self) -> float:
        if self.cancelled:
            raise LLMProviderError("transport")
        now = monotonic()
        if now >= self.deadline:
            raise LLMProviderError("total_timeout")
        if now >= self.connect_deadline:
            raise LLMProviderError("connect_timeout")
        return min(self.deadline, self.connect_deadline) - now

    def attach(self, connection_socket: socket.socket, *, connected: bool = True) -> bool:
        with self._lock:
            if self.cancelled:
                return False
            self.remaining()
            self._socket = connection_socket
            if connected:
                self.connected.set()
            return True

    def create_connection(self, address, timeout, source_address) -> socket.socket:
        """http.client hook. DNS and every address attempt share one budget."""
        self.remaining()
        addresses = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
        self.remaining()
        failure = "transport"
        for family, kind, proto, _, endpoint in addresses:
            self.remaining()
            try:
                sock = socket.socket(family, kind, proto)
            except OSError:
                continue
            try:
                if not self.attach(sock, connected=False):
                    raise LLMProviderError("transport")
                if source_address:
                    sock.bind(source_address)
                sock.settimeout(self.remaining())
                sock.connect(endpoint)
                # HTTPConnection may immediately issue a CONNECT tunnel request.
                sock.settimeout(self.remaining())
                return sock
            except OSError as error:
                sock.close()
                self.remaining()
                failure = "connect_timeout" if isinstance(error, TimeoutError) else "transport"
            except BaseException:
                sock.close()
                raise
        raise LLMProviderError(failure)

    def stop(self) -> None:
        self._stopped.set()
        with self._lock:
            sock, self._socket = self._socket, None
        if sock is not None:
            # shutdown interrupts reads even after ownership passed to HTTPResponse.
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except (OSError, AttributeError):
                pass

    def publish(self, event: TextDelta | CompletionFinish | _Failure) -> None:
        while not self.cancelled:
            try:
                self.events.put(event, timeout=_POLL_INTERVAL)
                return
            except Full:
                continue


class HTTPSConnection(_HTTPSConnection):
    """Keep http.client's CONNECT and SSL context, but expose the TLS socket before handshake."""

    transfer: _Transfer

    def connect(self) -> None:
        HTTPConnection.connect(self)
        self.sock.settimeout(self.transfer.remaining())
        self.sock = self._context.wrap_socket(
            self.sock, server_hostname=self._tunnel_host or self.host, do_handshake_on_connect=False,
        )
        if not self.transfer.attach(self.sock, connected=False):
            raise LLMProviderError("transport")
        self.sock.settimeout(self.transfer.remaining())
        self.sock.do_handshake()


class OpenAICompatibleProvider:
    def __init__(
        self,
        provider_id: str,
        base_url: str,
        secret_store: SecretStore,
        *,
        connect_timeout: float = 5.0,
        read_timeout: float = 20.0,
        total_timeout: float = 90.0,
        max_event_bytes: int = 256 * 1024,
        max_answer_bytes: int = 64 * 1024,
        max_stream_bytes: int = 4 * 1024 * 1024,
    ) -> None:
        if (
            not isinstance(provider_id, str) or not _PROVIDER_ID.fullmatch(provider_id)
            or not all(
                isinstance(value, (float, int)) and math.isfinite(value) and value > 0
                for value in (connect_timeout, read_timeout, total_timeout)
            )
            or not all(type(value) is int and value > 0 for value in (max_event_bytes, max_answer_bytes, max_stream_bytes))
        ):
            raise LLMProviderError("invalid_config")
        self._provider_id = provider_id
        self._base_url = validate_base_url(base_url)
        self._origin = normalize_origin(self._base_url)
        self._secret_store = secret_store
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout
        self._total_timeout = total_timeout
        self._max_event_bytes = max_event_bytes
        self._max_answer_bytes = max_answer_bytes
        self._max_stream_bytes = max_stream_bytes

    def stream(
        self, request: ChatCompletionRequest, cancel_event: Event
    ) -> Iterator[TextDelta | CompletionFinish]:
        if cancel_event.is_set():
            return
        deadline = monotonic() + self._total_timeout
        body = self._request_body(request)
        now = monotonic()
        if now >= deadline:
            raise LLMProviderError("total_timeout")
        connect_deadline = now + self._connect_timeout
        transfer = _Transfer(cancel_event, deadline, connect_deadline)
        if not _TRANSPORT_THREADS.acquire(blocking=False):
            raise LLMProviderError("transport")
        try:
            worker = Thread(target=self._run, args=(body, transfer), daemon=True, name="chat-provider-stream")
            if isinstance(cancel_event, ChatCancellation):
                cancel_event.transfer = transfer
            worker.start()
        except BaseException:
            _TRANSPORT_THREADS.release()
            raise
        if isinstance(cancel_event, ChatCancellation):
            cancel_event.transport = worker
        try:
            while not cancel_event.is_set():
                now = monotonic()
                if now >= deadline:
                    raise LLMProviderError("total_timeout")
                next_check = min(deadline - now, _POLL_INTERVAL)
                if not transfer.connected.is_set():
                    if now >= connect_deadline:
                        raise LLMProviderError("connect_timeout")
                    next_check = min(next_check, connect_deadline - now)
                try:
                    event = transfer.events.get(timeout=next_check)
                except Empty:
                    continue
                if cancel_event.is_set():
                    return
                if monotonic() >= deadline:
                    raise LLMProviderError("total_timeout")
                if isinstance(event, _Failure):
                    raise LLMProviderError(event.code, status_code=event.status_code)
                yield event
                if isinstance(event, CompletionFinish):
                    return
        finally:
            transfer.stop()
            if isinstance(cancel_event, ChatCancellation):
                cancel_event.transfer = None

    @staticmethod
    def _request_body(request: ChatCompletionRequest) -> bytes:
        if (
            not isinstance(request.model, str) or not request.model.strip() or not request.messages
            or any(
                not isinstance(message, ChatMessage)
                or message.role not in ("system", "user", "assistant")
                or not isinstance(message.content, str)
                for message in request.messages
            )
        ):
            raise LLMProviderError("invalid_request")
        try:
            return json.dumps({
                "model": request.model,
                "messages": [{"role": message.role, "content": message.content} for message in request.messages],
                "stream": True,
            }, ensure_ascii=False).encode("utf-8")
        except UnicodeError:
            raise LLMProviderError("invalid_request") from None

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream", "Connection": "close"}
        try:
            secret = self._secret_store.get_secret(self._provider_id, origin=self._origin)
        except SecretStoreError:
            raise LLMProviderError("credentials") from None
        preset = PROVIDER_PRESETS.get(self._provider_id)
        if secret is None:
            if preset is not None and preset.requires_api_key:
                raise LLMProviderError("credentials")
        elif valid_bearer_key(secret):
            headers["Authorization"] = f"Bearer {secret}"
        else:
            raise LLMProviderError("credentials")
        return headers

    def _run(self, body: bytes, transfer: _Transfer) -> None:
        try:
            self._send(body, transfer)
        except LLMProviderError as error:
            transfer.publish(_Failure(error.code, error.status_code))
        except TimeoutError:
            code = "read_timeout" if transfer.connected.is_set() else "connect_timeout"
            transfer.publish(_Failure(code))
        except IncompleteRead:
            transfer.publish(_Failure("incomplete_response"))
        except Exception:
            # Transport internals and credential backends can include sensitive
            # request or response values in their exception details.
            transfer.publish(_Failure("transport"))
        finally:
            _TRANSPORT_THREADS.release()

    def _send(self, body: bytes, transfer: _Transfer) -> None:
        transfer.remaining()
        headers = self._headers()
        transfer.remaining()
        url = urlsplit(self._base_url)
        if url.scheme == "https":
            proxy = _resolve_https_proxy(url.hostname or "", transfer)
            connect_timeout = transfer.remaining()
            if proxy is not None:
                proxy_host, proxy_port, tunnel_headers = proxy
                connection = HTTPSConnection(proxy_host, proxy_port, timeout=connect_timeout)
                connection.set_tunnel(url.hostname or "", url.port or 443, headers=tunnel_headers)
            else:
                connection = HTTPSConnection(url.hostname, url.port, timeout=connect_timeout)
            connection.transfer = transfer
        else:
            connection = HTTPConnection(url.hostname, url.port, timeout=transfer.remaining())
        connection._create_connection = transfer.create_connection
        # http.client's optional wire trace prints headers and bodies directly to stdout.
        connection.set_debuglevel(0)
        try:
            transfer.remaining()
            connection.connect()
            connection_socket = connection.sock
            if connection_socket is None:
                raise LLMProviderError("transport")
            if url.scheme == "http" and not _is_loopback(connection_socket.getpeername()[0]):
                raise LLMProviderError("invalid_config")
            if not transfer.attach(connection_socket):
                return
            remaining = transfer.deadline - monotonic()
            if remaining <= 0:
                raise LLMProviderError("total_timeout")
            connection_socket.settimeout(min(self._read_timeout, remaining))
            if transfer.cancelled:
                return
            connection.request("POST", url.path + "/chat/completions", body, headers)
            with connection.getresponse() as response:
                status = response.status
                if 300 <= status < 400:
                    raise LLMProviderError("redirect", status_code=status)
                if not 200 <= status < 300:
                    raise LLMProviderError("http_status", status_code=status)
                if response.headers.get_content_type() != "text/event-stream":
                    raise LLMProviderError("invalid_response")
                for event in self._parse_stream(_response_chunks(response)):
                    transfer.publish(event)
                    if transfer.cancelled:
                        break
        finally:
            connection.close()

    def _parse_stream(self, chunks: Iterable[bytes]) -> Iterator[TextDelta | CompletionFinish]:
        answer_bytes = 0
        finish_reason = None
        for event_type, data in _sse_events(chunks, self._max_event_bytes, self._max_stream_bytes):
            if event_type == "error":
                raise LLMProviderError("provider_error")
            if not data:
                continue
            if data.strip() == "[DONE]":
                yield CompletionFinish(finish_reason or "stop")
                return
            content, reason = _completion_parts(data)
            if content:
                try:
                    answer_bytes += len(content.encode("utf-8"))
                except UnicodeError:
                    raise LLMProviderError("invalid_response") from None
                if answer_bytes > self._max_answer_bytes:
                    raise LLMProviderError("response_too_large")
                yield TextDelta(content)
            if reason is not None:
                finish_reason = reason
        if finish_reason is None:
            raise LLMProviderError("incomplete_response")
        yield CompletionFinish(finish_reason)


def _response_chunks(response: HTTPResponse) -> Iterator[bytes]:
    while chunk := response.read1(8192):
        yield chunk
    if response.length:
        raise LLMProviderError("incomplete_response")


def _sse_events(
    chunks: Iterable[bytes], max_event_bytes: int, max_stream_bytes: int
) -> Iterator[tuple[str, str]]:
    decoder = codecs.getincrementaldecoder("utf-8-sig")()
    stream_bytes = 0
    event_bytes = 0
    line: list[str] = []
    data: list[str] = []
    event_type = ""
    after_cr = False

    def count_bytes(size: int, *, skip_event: bool = False) -> None:
        nonlocal stream_bytes, event_bytes
        stream_bytes += size
        if stream_bytes > max_stream_bytes:
            raise LLMProviderError("response_too_large")
        if not skip_event:
            event_bytes += size
            if event_bytes > max_event_bytes:
                raise LLMProviderError("event_too_large")

    try:
        for chunk in chunks:
            start = 0
            for boundary in _LINE_BREAK.finditer(chunk):
                end = boundary.start()
                if end == start and after_cr and boundary.group() == b"\n":
                    count_bytes(1, skip_event=True)
                    after_cr = False
                    start = end + 1
                    continue
                after_cr = boundary.group() == b"\r"
                count_bytes(end + 1 - start)
                # Include the ASCII line break so the decoder rejects a partial
                # UTF-8 character before it crosses a physical SSE line.
                line.append(decoder.decode(chunk[start:end + 1])[:-1])
                start = end + 1
                field_line = "".join(line)
                line.clear()
                if not field_line:
                    if data or event_type == "error":
                        yield event_type, "\n".join(data)
                    data.clear()
                    event_type = ""
                    event_bytes = 0
                    continue
                field, _, value = field_line.partition(":")
                if field == "data":
                    data.append(value.removeprefix(" "))
                elif field == "event":
                    event_type = value.removeprefix(" ")
                elif field == "":
                    # A comment-only heartbeat does not accumulate across lines.
                    if not data and not event_type:
                        event_bytes = 0
            if start < len(chunk):
                after_cr = False
                count_bytes(len(chunk) - start)
                line.append(decoder.decode(chunk[start:]))
        decoder.decode(b"", final=True)
    except UnicodeError:
        raise LLMProviderError("invalid_response") from None
    if line or data or event_type:
        raise LLMProviderError("incomplete_response")


def _completion_parts(data: str) -> tuple[str, str | None]:
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        raise LLMProviderError("invalid_response") from None
    if not isinstance(payload, dict):
        raise LLMProviderError("invalid_response")
    if payload.get("error") is not None:
        raise LLMProviderError("provider_error")
    choices = payload.get("choices", [])
    if not isinstance(choices, list):
        raise LLMProviderError("invalid_response")
    for position, choice in enumerate(choices):
        if not isinstance(choice, dict):
            raise LLMProviderError("invalid_response")
        if choice.get("index", position) != 0:
            continue
        delta = choice.get("delta")
        if delta is not None and not isinstance(delta, dict):
            raise LLMProviderError("invalid_response")
        content = (delta or {}).get("content")
        reason = choice.get("finish_reason")
        if (content is not None and not isinstance(content, str)) or (reason is not None and not isinstance(reason, str)):
            raise LLMProviderError("invalid_response")
        if reason is not None and reason not in _FINISH_REASONS:
            reason = "unknown"
        return content or "", reason
    return "", None
