"""User feedback submission service with optional sanitized diagnostics."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import platform
import threading
from typing import Any, Callable
import urllib.error
import urllib.request

from PySide6.QtCore import QObject, Qt, Signal

from ._pack_archive_io import open_http, validate_http_url
from .diagnostic_redaction import (
    redact_sensitive_text,
    registered_secrets_snapshot,
    log_redaction_ready,
    sanitize_feedback_payload,
)
from .product import PRODUCT_VERSION, resolve_server_url


_LOGGER = logging.getLogger(__name__)

FEEDBACK_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("bug", "Bug 反馈"),
    ("feature", "功能建议"),
    ("pet_wish", "宠物许愿"),
    ("other", "其他反馈"),
)
MAX_FEEDBACK_CHARS = 4000
_LOG_TAIL_MARGIN_BYTES = 64 * 1024


def collect_os_info() -> str:
    system = platform.system() or "Unknown"
    release = platform.release()
    machine = platform.machine()
    py_ver = platform.python_version()
    return f"{system} {release} ({machine}) / Python {py_ver}".strip()


def sanitize_log_text(text: str) -> str:
    return redact_sensitive_text(text)


def collect_sanitized_log_tail(
    log_path: Path | None, *, max_lines: int = 40, max_chars: int = 6000, extra_secrets: tuple[str, ...] = ()
) -> str:
    if log_path is None or max_lines <= 0 or max_chars <= 0 or not log_redaction_ready():
        return ""
    read_budget = max_chars * 4 + _LOG_TAIL_MARGIN_BYTES
    try:
        with Path(log_path).open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            start = max(0, size - read_budget)
            stream.seek(start)
            raw = stream.read(min(size, read_budget)).decode("utf-8", errors="replace")
    except OSError:
        return ""
    secrets = extra_secrets + registered_secrets_snapshot()
    lines = redact_sensitive_text(raw, extra_secrets=secrets).splitlines()
    if start:
        # The first line can begin inside an arbitrarily long credential. A
        # registered multiline secret can also have continuation lines here.
        discard = max((len(secret.splitlines()) for secret in secrets), default=1)
        # A key just outside the window can introduce a quoted JSON value on
        # the next nonblank line, or an indented header continuation.
        while discard < len(lines) and (
            not lines[discard] or lines[discard].startswith((" ", "\t", '"', "'"))
        ):
            discard += 1
        lines = lines[discard:]
    return "\n".join(lines[-max_lines:]).strip()[-max_chars:]


def submit_feedback(
    server_url: str,
    payload: dict[str, Any],
    *,
    timeout: float = 12.0,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    base = validate_http_url(server_url, pack_name="反馈服务器")
    url = f"{base.rstrip('/')}/api/v1/feedback"
    body = json.dumps(sanitize_feedback_payload(payload), ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "User-Agent": f"DesktopCompanion/{PRODUCT_VERSION}",
        },
        method="POST",
    )
    try:
        response = (open_http(request, timeout=timeout, same_origin=True) if opener is None
                    else opener(request, timeout=timeout))
        with response:
            raw = response.read(64 * 1024)
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            err_json = json.loads(error.read(8192).decode("utf-8"))
            if isinstance(err_json, dict) and err_json.get("error"):
                detail = str(err_json["error"])
        except Exception:
            detail = ""
        raise RuntimeError(sanitize_log_text(detail) or f"服务器拒绝了请求（HTTP {error.code}）。") from None
    except urllib.error.URLError:
        raise RuntimeError("无法连接到反馈服务器，请检查网络连接后重试。") from None
    except TimeoutError:
        raise RuntimeError("提交反馈超时，请稍后重试。") from None
    except OSError as error:
        raise RuntimeError(f"发送反馈失败：{sanitize_log_text(str(error))}") from None

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RuntimeError("服务器返回了无效的响应格式。") from None
    if not isinstance(data, dict) or not data.get("ok"):
        detail = data.get("error") if isinstance(data, dict) else ""
        raise RuntimeError(sanitize_log_text(str(detail or "提交失败。")))
    return data


def _ticket_id(value: object) -> int | None:
    # Ticket numbers are optional and submitted(int) is a signed Qt int.
    # Bound the string before conversion (Unicode isdigit includes e.g. ²).
    if isinstance(value, str) and 1 <= len(value) <= 10 and value.isascii() and value.isdecimal():
        value = int(value)
    return value if type(value) is int and 0 < value <= 2**31 - 1 else None


@dataclass(frozen=True, slots=True)
class FeedbackSnapshot:
    submitting: bool = False
    last_ticket_id: int | None = None
    last_message: str = ""
    last_error: str = ""


class FeedbackController(QObject):
    """Non-blocking Qt controller for submitting user feedback."""

    stateChanged = Signal()
    submitted = Signal(int)

    _submitFinished = Signal(bool, object, str)

    def __init__(
        self,
        *,
        server_url: str | None = None,
        app_version: str = PRODUCT_VERSION,
        log_path: Path | None = None,
        submitter: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        logger: logging.Logger | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.server_url = resolve_server_url(server_url)
        self.app_version = app_version
        self.log_path = Path(log_path) if log_path is not None else None
        self._submitter = submitter or submit_feedback
        self._logger = logger or _LOGGER
        self._snapshot = FeedbackSnapshot()
        self._stopped = False

        self._submitFinished.connect(self._on_submit_finished, Qt.ConnectionType.QueuedConnection)

    @property
    def snapshot(self) -> FeedbackSnapshot:
        return self._snapshot

    def _set_snapshot(self, snapshot: FeedbackSnapshot) -> None:
        self._snapshot = snapshot
        self.stateChanged.emit()

    def submit(
        self,
        *,
        category: str,
        content: str,
        contact: str = "",
        include_diagnostics: bool = True,
        pet_id: str = "",
    ) -> bool:
        if self._stopped or self._snapshot.submitting:
            return False
        cleaned = (content or "").strip()
        if not cleaned:
            self._set_snapshot(
                FeedbackSnapshot(submitting=False, last_error="请先填写反馈内容后再提交。")
            )
            return False
        if len(cleaned) > MAX_FEEDBACK_CHARS:
            self._set_snapshot(
                FeedbackSnapshot(
                    submitting=False,
                    last_error=f"反馈内容不能超过 {MAX_FEEDBACK_CHARS} 字。",
                )
            )
            return False
        valid_keys = {key for key, _ in FEEDBACK_CATEGORIES}
        normalized_category = category if category in valid_keys else "other"

        # Capture a sanitized copy while the draft's credentials are still
        # registered. They may rotate before the worker serializes the request.
        secrets = registered_secrets_snapshot()
        draft = {
            "category": normalized_category,
            "content": content,
            "contact": contact or "",
            "app_version": self.app_version,
            "pet_id": (pet_id or "") if include_diagnostics else "",
        }
        payload = {key: redact_sensitive_text(value, extra_secrets=secrets) for key, value in draft.items()}
        payload["content"] = payload["content"].strip()
        if len(payload["content"]) > MAX_FEEDBACK_CHARS:
            self._set_snapshot(
                FeedbackSnapshot(last_error=f"脱敏后的反馈内容不能超过 {MAX_FEEDBACK_CHARS} 字。")
            )
            return False

        self._set_snapshot(
            FeedbackSnapshot(submitting=True, last_message="正在提交反馈到杭州服务器…")
        )
        worker = threading.Thread(
            target=self._run_submit,
            args=(payload, include_diagnostics, self.log_path, secrets),
            name="DesktopCompanionFeedbackSubmit",
            daemon=True,
        )
        try:
            worker.start()
        except RuntimeError:
            self._set_snapshot(FeedbackSnapshot(last_error="无法启动反馈提交，请稍后重试。"))
            return False
        return True

    def _run_submit(
        self, payload: dict[str, Any], diagnostics: bool, log_path: Path | None, secrets: tuple[str, ...],
    ) -> None:
        try:
            secrets += registered_secrets_snapshot()
            payload["os_info"] = collect_os_info() if diagnostics else ""
            payload["extra_info"] = collect_sanitized_log_tail(log_path, extra_secrets=secrets) if diagnostics else ""
            payload = {key: redact_sensitive_text(value, extra_secrets=secrets) for key, value in payload.items()}
            # A new credential can overlap a truncation boundary in the original draft.
            payload["contact"] = payload["contact"].strip()[:200]
            payload["pet_id"] = payload["pet_id"].strip()[:64]
            if len(payload["content"]) > MAX_FEEDBACK_CHARS:
                raise ValueError(f"脱敏后的反馈内容不能超过 {MAX_FEEDBACK_CHARS} 字。")
            if self._stopped:
                return
            result = self._submitter(self.server_url, payload)
        except Exception as error:
            if not self._stopped:
                self._submitFinished.emit(False, None, redact_sensitive_text(str(error), extra_secrets=secrets))
            return
        if not self._stopped:
            self._submitFinished.emit(True, result, "")

    def _on_submit_finished(self, ok: bool, result: object, error: str) -> None:
        if self._stopped:
            return
        if not ok or not isinstance(result, dict):
            error = sanitize_log_text(error)
            self._logger.warning("Feedback submission failed: %s", error)
            self._set_snapshot(
                FeedbackSnapshot(
                    submitting=False,
                    last_error=error or "提交失败，请稍后重试。",
                )
            )
            return
        ticket_id = _ticket_id(result.get("id"))
        suffix = f"（反馈编号 #{ticket_id}）" if ticket_id is not None else ""
        self._set_snapshot(
            FeedbackSnapshot(
                submitting=False,
                last_ticket_id=ticket_id,
                last_message=f"已收到你的反馈{suffix}，感谢支持桌面灵伴！",
                last_error="",
            )
        )
        if ticket_id is not None:
            self.submitted.emit(ticket_id)

    def shutdown(self) -> None:
        self._stopped = True
