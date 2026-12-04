"""User feedback submission service with optional sanitized diagnostics."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import platform
import re
import threading
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from PySide6.QtCore import QObject, Qt, Signal

from .product import PRODUCT_VERSION, resolve_server_url


_LOGGER = logging.getLogger(__name__)

FEEDBACK_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("bug", "Bug 反馈"),
    ("feature", "功能建议"),
    ("pet_wish", "宠物许愿"),
    ("other", "其他反馈"),
)
MAX_FEEDBACK_CHARS = 4000
_WINDOWS_USER_RE = re.compile(r"([A-Za-z]:\\Users\\)([^\\/\s]+)", re.IGNORECASE)


def collect_os_info() -> str:
    system = platform.system() or "Unknown"
    release = platform.release()
    machine = platform.machine()
    py_ver = platform.python_version()
    return f"{system} {release} ({machine}) / Python {py_ver}".strip()


def sanitize_log_text(text: str) -> str:
    """Redact local Windows username segments from diagnostic paths."""
    sanitized = _WINDOWS_USER_RE.sub(r"\1<user>", text)
    username = os.environ.get("USERNAME", "").strip()
    if username and len(username) >= 2:
        sanitized = sanitized.replace(f"\\{username}\\", "\\<user>\\")
    return sanitized


def collect_sanitized_log_tail(
    log_path: Path | None, *, max_lines: int = 40, max_chars: int = 6000
) -> str:
    if log_path is None:
        return ""
    path = Path(log_path)
    if not path.is_file():
        return ""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = raw.splitlines()[-max_lines:]
    text = sanitize_log_text("\n".join(lines).strip())
    if len(text) > max_chars:
        text = text[-max_chars:]
    return text


def submit_feedback(
    server_url: str,
    payload: dict[str, Any],
    *,
    timeout: float = 12.0,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    parsed = urllib.parse.urlparse((server_url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("无效的反馈服务器地址。")
    url = f"{parsed.geturl().rstrip('/')}/api/v1/feedback"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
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
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(request, timeout=timeout) as response:
            raw = response.read(64 * 1024)
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            err_json = json.loads(error.read(8192).decode("utf-8"))
            if isinstance(err_json, dict) and err_json.get("error"):
                detail = str(err_json["error"])
        except Exception:
            detail = ""
        raise RuntimeError(detail or f"服务器拒绝了请求（HTTP {error.code}）。") from error
    except urllib.error.URLError as error:
        raise RuntimeError("无法连接到反馈服务器，请检查网络连接后重试。") from error
    except TimeoutError as error:
        raise RuntimeError("提交反馈超时，请稍后重试。") from error
    except OSError as error:
        raise RuntimeError(f"发送反馈失败：{error}") from error

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise RuntimeError("服务器返回了无效的响应格式。") from error
    if not isinstance(data, dict) or not data.get("ok"):
        raise RuntimeError(str(data.get("error") if isinstance(data, dict) else "") or "提交失败。")
    return data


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

        payload: dict[str, Any] = {
            "category": normalized_category,
            "content": cleaned,
            "contact": (contact or "").strip()[:200],
            "app_version": self.app_version,
            "pet_id": (pet_id or "").strip()[:64] if include_diagnostics else "",
            "os_info": collect_os_info() if include_diagnostics else "",
            "extra_info": (
                collect_sanitized_log_tail(self.log_path) if include_diagnostics else ""
            ),
        }

        self._set_snapshot(
            FeedbackSnapshot(submitting=True, last_message="正在提交反馈到杭州服务器…")
        )
        worker = threading.Thread(
            target=self._run_submit,
            args=(payload,),
            name="DesktopCompanionFeedbackSubmit",
            daemon=True,
        )
        worker.start()
        return True

    def _run_submit(self, payload: dict[str, Any]) -> None:
        try:
            result = self._submitter(self.server_url, payload)
        except Exception as error:
            if not self._stopped:
                self._submitFinished.emit(False, None, str(error))
            return
        if not self._stopped:
            self._submitFinished.emit(True, result, "")

    def _on_submit_finished(self, ok: bool, result: object, error: str) -> None:
        if self._stopped:
            return
        if not ok or not isinstance(result, dict):
            self._logger.warning("Feedback submission failed: %s", error)
            self._set_snapshot(
                FeedbackSnapshot(
                    submitting=False,
                    last_error=error or "提交失败，请稍后重试。",
                )
            )
            return
        ticket_id = int(result["id"]) if str(result.get("id", "")).isdigit() else None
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
