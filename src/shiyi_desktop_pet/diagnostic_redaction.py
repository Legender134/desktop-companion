"""Redact credentials and local usernames from logs and feedback diagnostics."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
import json
import logging
import os
import re
import threading
from typing import Any
from urllib.parse import quote, quote_plus, unquote_plus


_REDACTED = "[REDACTED_SECRET]"
_FEEDBACK_FIELDS = {"category", "content", "contact", "app_version", "pet_id", "os_info", "extra_info"}
_WINDOWS_USER_RE = re.compile(r"([A-Za-z]:\\Users\\)([^\\/\s]+)", re.IGNORECASE)
_SECRETS: Counter[str] = Counter()
_STORE_SECRETS: dict[object, str] = {}
_SECRETS_LOCK = threading.Lock()
_GENERATION = 0
_MATCHER_GENERATION = -1
_MATCHER: re.Pattern[str] | None = None
_MATCHED_SECRETS: frozenset[str] = frozenset()
_LOG_REDACTION_READY = True

_SECRET_FIELDS = (
    "access_key", "access_key_id", "access_token", "api_key", "api_secret",
    "api_token", "auth_token", "authorization", "bearer_token", "bot_token",
    "client_secret", "cookie", "credentials", "id_token", "passphrase",
    "passwd", "password", "private_key", "proxy_authorization", "pwd",
    "refresh_token", "secret", "secret_key", "session_token", "set_cookie",
    "subscription_key", "token", "x_access_token", "x_api_key", "x_auth_token",
    "x_goog_api_key",
)
_FIELD_SEPARATOR_RE = re.compile(r"[-_ ]")
_SECRET_FIELD_NAMES = {field.replace("_", "") for field in _SECRET_FIELDS}
_FIELD_NAME = "(?:" + "|".join(field.replace("_", "[-_ ]?") for field in _SECRET_FIELDS) + ")"
_AUTH_SCHEME = r"(?:(?:bearer|basic|digest|negotiate|token)[ \t]+)?"

# The alternatives in quoted values consume disjoint characters. Possessive
# repeats keep unterminated quotes from causing repeated scans of their contents.
_FIELD_RE = re.compile(
    rf"""
    (?<![\w.?&/-])
    (?P<key_quote>"|'|\\")?{_FIELD_NAME}(?(key_quote)(?P=key_quote))
    (?(key_quote)[ \t\r\n]*|[ \t]*)(?:(?P<colon>:)|=)
    (?(key_quote)[ \t\r\n]*+|[ \t]*+)
    (?:
        "(?P<double_quoted>(?:[^"\\\r\n]|\\[^\r\n])*+)"
      | '(?P<single_quoted>(?:[^'\\\r\n]|\\[^\r\n])*+)'
      | \\"(?P<escaped_quoted>(?:[^"\\\r\n]|\\\\(?:\\"|\\\\|[^\\\r\n])|\\(?!")[^\\\r\n])*+)\\"
      | (?:"|'|\\")(?P<unterminated>[^\r\n]+)
      | {_AUTH_SCHEME}
        (?(key_quote)
            (?P<scalar>[^\s,{{}}\[\]<>"')]+)
          | (?(colon)
                (?P<header>[^\r\n]+)
              | (?P<unquoted>[^\s,{{}}\[\]<>"')]+)
            )
        )
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)
_QUERY_NAME_RE = re.compile(r"""[?&]([^=?&\s#'"<>]+)=""")
_QUERY_VALUE_RE = re.compile(r"""[^&\s#'"<>]+""")
_BEARER_RE = re.compile(
    r"(?<![\w.-])bearer[ \t]+(?P<secret>[A-Za-z0-9._~+/%=-]+)",
    re.IGNORECASE,
)
_PROVIDER_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?P<secret>"
    r"(?:sk-(?>proj-|ant-api\d+-|ant-|svcacct-|or-v1-|live-|test-|)|ark-)[A-Za-z0-9_-]{14,}"
    r"|AIza[A-Za-z0-9_-]{12,})"
)
_URL_USERINFO_RE = re.compile(
    r"(?<![\w+.-])[a-z][a-z0-9+.-]*://(?P<secret>[^\s/?#'\"<>]+)@", re.IGNORECASE
)
_PERCENT_ESCAPE_RE = re.compile(r"%([0-9A-F])([0-9A-F])")
_REDACTED_RE = re.compile(re.escape(_REDACTED))


def register_secret(secret: str | None) -> None:
    """Track a credential for as long as at least one owner registers it."""
    global _GENERATION
    if secret:
        with _SECRETS_LOCK:
            if not _SECRETS[secret]:
                _GENERATION += 1
            _SECRETS[secret] += 1


def unregister_secret(secret: str | None) -> None:
    """Release one registration without affecting other owners."""
    global _GENERATION
    if secret:
        with _SECRETS_LOCK:
            if _SECRETS[secret] > 1:
                _SECRETS[secret] -= 1
            elif _SECRETS.pop(secret, None):
                _GENERATION += 1


def bind_store_secret(owner: object, secret: str | None) -> None:
    """Update one store entry without releasing another entry's registration."""
    global _GENERATION
    with _SECRETS_LOCK:
        if _STORE_SECRETS.get(owner) == secret:
            return
        _GENERATION += 1
        if secret is None:
            _STORE_SECRETS.pop(owner, None)
        else:
            _STORE_SECRETS[owner] = secret


def clear_registered_secrets() -> None:
    global _GENERATION, _LOG_REDACTION_READY
    with _SECRETS_LOCK:
        _SECRETS.clear()
        _STORE_SECRETS.clear()
        _GENERATION += 1
        _LOG_REDACTION_READY = True


def set_log_redaction_ready(ready: bool) -> None:
    global _LOG_REDACTION_READY
    with _SECRETS_LOCK:
        _LOG_REDACTION_READY = ready


def log_redaction_ready() -> bool:
    with _SECRETS_LOCK:
        return _LOG_REDACTION_READY


def registered_secrets_snapshot() -> tuple[str, ...]:
    """Take an immutable snapshot of the active credentials."""
    with _SECRETS_LOCK:
        return tuple(dict.fromkeys((*_SECRETS, *_STORE_SECRETS.values())))


def _percent_escape_pattern(match: re.Match[str]) -> str:
    return "%" + "".join(
        digit if digit.isdigit() else f"[{digit}{digit.lower()}]"
        for digit in match.groups()
    )


def _known_secret_pattern(secrets: Iterable[str]) -> re.Pattern[str] | None:
    variants: set[tuple[str, bool]] = set()
    for secret in secrets:
        if not secret:
            continue
        # Text-mode log I/O can translate line endings in multiline credentials.
        lf_secret = secret.replace("\r\n", "\n")
        for spelling in {secret, lf_secret, lf_secret.replace("\n", "\r\n")}:
            variants.add((spelling, False))
            variants.add((repr(spelling)[1:-1], False))
            for ensure_ascii in (False, True):
                escaped = json.dumps(spelling, ensure_ascii=ensure_ascii)[1:-1]
                variants.add((escaped, False))
                variants.add((escaped.replace("/", r"\/"), False))
            for encoded in (
                quote(spelling, safe="", errors="surrogatepass"),
                quote(spelling, errors="surrogatepass"),
                quote_plus(spelling, errors="surrogatepass"),
                quote_plus(spelling, safe="/", errors="surrogatepass"),
            ):
                variants.add((encoded, encoded != spelling))
    if not variants:
        return None

    patterns = []
    for variant, is_url_encoded in sorted(variants, key=lambda item: (-len(item[0]), item)):
        pattern = re.escape(variant)
        if is_url_encoded:
            pattern = _PERCENT_ESCAPE_RE.sub(_percent_escape_pattern, pattern)
        patterns.append(pattern)

    # Match at every start position so partially overlapping secrets are covered.
    return re.compile("(?=(" + "|".join(patterns) + "))")


def _known_secret_spans(text: str, pattern: re.Pattern[str]) -> Iterable[tuple[int, int]]:
    markers = iter(_REDACTED_RE.finditer(text))
    marker = next(markers, None)
    for match in pattern.finditer(text):
        start, end = match.span(1)
        while marker is not None and marker.end() <= start:
            marker = next(markers, None)
        if marker is None or start < marker.start() or end > marker.end():
            yield start, end


def _registered_matcher() -> tuple[re.Pattern[str] | None, frozenset[str]]:
    global _MATCHER, _MATCHER_GENERATION, _MATCHED_SECRETS
    while True:
        with _SECRETS_LOCK:
            if _MATCHER_GENERATION == _GENERATION:
                return _MATCHER, _MATCHED_SECRETS
            generation = _GENERATION
            values = frozenset((*_SECRETS, *_STORE_SECRETS.values()))
        matcher = _known_secret_pattern(values)
        with _SECRETS_LOCK:
            if generation != _GENERATION:
                continue
            _MATCHER = matcher
            _MATCHED_SECRETS = values
            _MATCHER_GENERATION = generation
            return matcher, values


def _redact_text(text: str, *known_patterns: re.Pattern[str] | None, local_draft: bool = False) -> str:
    # Local prose can discuss fields such as "token:" or "Cookie:" without
    # containing a value. Only outgoing diagnostics use the broad field rule.
    spans = [] if local_draft else [match.span(match.lastgroup) for match in _FIELD_RE.finditer(text)]
    for match in _QUERY_NAME_RE.finditer(text):
        name = _FIELD_SEPARATOR_RE.sub("", unquote_plus(match[1])).lower()
        if name in _SECRET_FIELD_NAMES and (value := _QUERY_VALUE_RE.match(text, match.end())):
            spans.append(value.span())
    # "bearer of bad news" is ordinary prose. Actual provider keys and
    # registered values are always protected, including in local editors.
    for pattern in (_PROVIDER_KEY_RE, _URL_USERINFO_RE):
        spans.extend(match.span("secret") for match in pattern.finditer(text))
    if not local_draft:
        spans.extend(match.span("secret") for match in _BEARER_RE.finditer(text))
    for pattern in known_patterns:
        if pattern is not None:
            spans.extend(_known_secret_spans(text, pattern))

    if spans:
        merged: list[tuple[int, int]] = []
        for start, end in sorted(spans):
            if merged and start < merged[-1][1]:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))

        parts = []
        cursor = 0
        for start, end in merged:
            parts.extend((text[cursor:start], _REDACTED))
            cursor = end
        parts.append(text[cursor:])
        text = "".join(parts)

    if local_draft:
        return text
    text = _WINDOWS_USER_RE.sub(r"\1<user>", text)
    username = os.environ.get("USERNAME", "").strip()
    if username and len(username) >= 2:
        text = text.replace(f"\\{username}\\", "\\<user>\\")
    return text


def redact_sensitive_text(text: str, *, extra_secrets: Iterable[str] = ()) -> str:
    """Mask registered credentials, recognizable credential fields and usernames."""
    pattern, registered = _registered_matcher()
    extra = set(filter(None, extra_secrets)) - registered
    return _redact_text(text, pattern, _known_secret_pattern(extra) if extra else None)


def redact_draft_credentials(text: str, *, extra_secrets: Iterable[str] = ()) -> str:
    """Protect credentials in local editor drafts without rewriting ordinary file paths."""
    pattern, registered = _registered_matcher()
    extra = set(filter(None, extra_secrets)) - registered
    return _redact_text(text, pattern, _known_secret_pattern(extra) if extra else None, local_draft=True)


def sanitize_feedback_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Build a redacted copy of a JSON payload using one credential snapshot."""
    pattern, _ = _registered_matcher()

    def sanitize(value: Any, *, at_root: bool = False) -> Any:
        if isinstance(value, str):
            return _redact_text(value, pattern)
        if isinstance(value, dict):
            return {
                (key if at_root and key in _FEEDBACK_FIELDS else sanitize(key)): (
                    _REDACTED
                    if isinstance(key, str)
                    and _FIELD_SEPARATOR_RE.sub("", key).lower() in _SECRET_FIELD_NAMES
                    else sanitize(item)
                )
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [sanitize(item) for item in value]
        if isinstance(value, tuple):
            return tuple(sanitize(item) for item in value)
        return value

    # Fixed request field names carry no user data. A short credential can
    # match part of "content" without making that protocol key sensitive.
    return sanitize(payload, at_root=True)


class RedactingFormatter(logging.Formatter):
    """Mask the complete formatted record, including traceback and stack text."""

    def format(self, record: logging.LogRecord) -> str:
        try:
            if not log_redaction_ready():
                return "Diagnostic text withheld while credential redaction is unavailable."
            return redact_sensitive_text(super().format(record))
        except Exception:
            # Logging's default error handler prints the original message and args.
            return "Unable to format log record."
