"""Zero-dependency Python 3.12 update & feedback server for DesktopCompanion (桌面灵伴)."""

from __future__ import annotations

import argparse
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import csv
import hashlib
import hmac
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
from ipaddress import IPv6Address, ip_address
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import struct
import tempfile
import threading
import time
from typing import Any, BinaryIO, Iterator
from types import MappingProxyType
from urllib.parse import parse_qs, unquote, urlparse, urlsplit
import zipfile
import zlib


_LOGGER = logging.getLogger("desktop_companion_server")
_TZ_SHANGHAI = timezone(timedelta(hours=8))

VALID_CATEGORIES = frozenset({"bug", "feature", "pet_wish", "other"})
VALID_STATUSES = frozenset({"new", "in_progress", "resolved", "ignored"})
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_PET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_RANGE_RE = re.compile(r"bytes=([0-9]{0,19})-([0-9]{0,19})", re.IGNORECASE)
_HOST_RE = re.compile(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]{1,254})(?::([0-9]{1,5}))?")
_HOST_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_WINDOWS_DEVICE_RE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])(?:\.|$)", re.I)
_UNINSTALL_FILE_RE = re.compile(r"unins.*\.(?:exe|dat|msg)", re.I)

SESSION_COOKIE_NAME = "companion_admin_session"
SESSION_TTL_SECONDS = 24 * 3600
MAX_FEEDBACK_BODY_BYTES = 64 * 1024
MAX_METADATA_BODY_BYTES = 64 * 1024
STREAM_CHUNK_BYTES = 64 * 1024
MAX_RELEASE_HASHES = 2000
MAX_RELEASE_HASH_BODY_BYTES = 160 * 1024
MAX_RELEASE_FILES_BODY_BYTES = 4 * 1024 * 1024
MAX_RELEASE_FILES = 10000
HTTP_WORKERS = 32
HTTP_PENDING_REQUESTS = 32
_CLIENT_DISCONNECTS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)
MAX_PET_PREVIEW_BYTES = 4 * 1024 * 1024
_MIB = 1024**2
_LEGACY_MODULAR_ARCHIVE_BYTES = 2560 * _MIB
_ADDON_ARCHIVE_BYTES = 8192 * _MIB
_ADDON_ARCHIVE_MEMBERS = 8192
_ADDON_MEMBER_BYTES = 256 * _MIB
_ADDON_ARCHIVE_HEADER = "X-DesktopCompanion-Addon-Archive"
_PET_PREVIEW_TYPES = {".png": "image/png", ".webp": "image/webp"}
_PET_TIER_LABELS = {"standard": "轻享", "hd": "原画", "uhd": "母带"}


def _now_iso() -> str:
    return datetime.now(_TZ_SHANGHAI).isoformat(timespec="seconds")


def _safe_csv_cell(value: object) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _is_safe_filename(name: str) -> bool:
    if not name or name in {".", ".."} or ".." in name:
        return False
    return bool(_SAFE_FILENAME_RE.match(name))


def _valid_public_host(value: str) -> bool:
    match = _HOST_RE.fullmatch(value)
    if match is None:
        return False
    host, port = match.groups()
    if port and not 1 <= int(port) <= 65535:
        return False
    if host.startswith("["):
        try:
            IPv6Address(host[1:-1])
        except ValueError:
            return False
        return True
    hostname = host.removesuffix(".")
    return len(hostname) <= 253 and all(
        _HOST_LABEL_RE.fullmatch(label) for label in hostname.split(".")
    )


def _metadata_int(payload: dict[str, Any], field: str, default: int) -> int:
    value = payload.get(field, default)
    if value is None or value == "":
        return default
    try:
        if type(value) in (int, float, str):
            return int(value)
    except (ValueError, OverflowError):
        pass
    raise ValueError(f"{field} 必须是有限数字")


def _metadata_float(payload: dict[str, Any], field: str, default: float) -> float:
    value = payload.get(field, default)
    if value is None or value == "":
        return default
    try:
        if type(value) in (int, float, str):
            number = float(value)
            if -float("inf") < number < float("inf"):
                return number
    except (ValueError, OverflowError):
        pass
    raise ValueError(f"{field} 必须是有限数字")


def _release_path_parts(value: object) -> list[str]:
    """Validate a portable relative path before publishing to Windows clients."""
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError("发布文件路径无效")
    parts = value.split("/")
    if parts[0].casefold() == ".installed-manifest.json":
        raise ValueError("发布清单不能包含本地安装清单")
    for part in parts:
        if (not part or len(part) > 255 or part.endswith((".", " "))
                or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF or char in '<>:"\\|?*' for char in part)
                or _WINDOWS_DEVICE_RE.match(part)):
            raise ValueError("发布文件路径无效")
    if any(_UNINSTALL_FILE_RE.fullmatch(part) for part in parts):
        raise ValueError("发布清单不能包含卸载程序文件")
    return parts


def _release_hashes(value: object) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_RELEASE_HASHES:
        raise ValueError("hashes 数量超出范围")
    if any(not isinstance(item, str) or not _SHA256_RE.fullmatch(item.lower()) for item in value):
        raise ValueError("无效的 SHA-256")
    return list(dict.fromkeys(item.lower() for item in value))


def _serialize_release_files(manifest: dict[str, Any]) -> bytes:
    """Encode the same files manifest for publishing, storage and HTTP responses."""
    return json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _path_mode(path: Path) -> int:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 0
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return 0
    return info.st_mode


@dataclass(frozen=True)
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 47635
    data_dir: Path = Path("./data")
    admin_password: str = ""
    session_secret: str = ""
    public_base_url: str = ""
    max_upload_mb: int = 8192
    initial_version: str = "3.0.0"
    rate_limit_max: int = 10
    rate_limit_window_sec: int = 600
    login_limit_max: int = 10
    login_limit_window_sec: int = 900

    trusted_proxies: tuple[str, ...] = ("127.0.0.1", "::1")
    signed_pack_catalog_dir: Path | None = None

    @classmethod
    def from_env(cls) -> ServerConfig:
        signed_dir = os.environ.get("COMPANION_SIGNED_PACK_CATALOG_DIR", "").strip()
        return cls(
            host=os.environ.get("COMPANION_HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=int(os.environ.get("COMPANION_PORT", "47635")),
            data_dir=Path(os.environ.get("COMPANION_DATA_DIR", "./data")).resolve(),
            admin_password=os.environ.get("COMPANION_ADMIN_PASSWORD", ""),
            session_secret=os.environ.get("COMPANION_SESSION_SECRET", "") or secrets.token_hex(32),
            public_base_url=os.environ.get("COMPANION_PUBLIC_BASE_URL", "").strip().rstrip("/"),
            trusted_proxies=tuple(ip.strip() for ip in os.environ.get("COMPANION_TRUSTED_PROXIES", "127.0.0.1,::1").split(",") if ip.strip()),
            max_upload_mb=max(1, int(os.environ.get("COMPANION_MAX_UPLOAD_MB", "8192"))),
            signed_pack_catalog_dir=Path(signed_dir).resolve() if signed_dir else None,
            initial_version=os.environ.get("COMPANION_INITIAL_VERSION", "3.0.0").strip() or "3.0.0",
            rate_limit_max=max(1, int(os.environ.get("COMPANION_RATE_LIMIT_MAX", "10"))),
            rate_limit_window_sec=max(1, int(os.environ.get("COMPANION_RATE_LIMIT_WINDOW_SEC", "600"))),
            login_limit_max=max(1, int(os.environ.get("COMPANION_LOGIN_LIMIT_MAX", "10"))),
            login_limit_window_sec=max(1, int(os.environ.get("COMPANION_LOGIN_LIMIT_WINDOW_SEC", "900"))),
        )


class SlidingWindowLimiter:
    """Thread-safe per-key sliding window rate limiter."""

    def __init__(self, max_events: int, window_seconds: int) -> None:
        self._max = max(1, max_events)
        self._window = max(1, window_seconds)
        self._lock = threading.Lock()
        self._next_prune = 0.0
        self._buckets: dict[str, deque[float]] = {}

    def _prune(self, now: float) -> None:
        if now >= self._next_prune:
            cutoff = now - self._window
            self._buckets = {key: values for key, values in self._buckets.items()
                             if values and values[-1] > cutoff}
            self._next_prune = now + self._window

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            self._prune(now)
            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self._max:
                return False
            bucket.append(now)
            return True

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            self._prune(now)
            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self._max:
                bucket.popleft()
            bucket.append(now)

    def is_blocked(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            self._prune(now)
            bucket = self._buckets.get(key)
            if not bucket:
                return False
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            return len(bucket) >= self._max

    def reset(self, key: str) -> None:
        with self._lock:
            self._buckets.pop(key, None)


class SessionManager:
    """Stateless HMAC-SHA256 signed session tokens."""

    def __init__(self, secret: str, ttl_seconds: int = SESSION_TTL_SECONDS) -> None:
        self._secret = (secret or secrets.token_hex(32)).encode("utf-8")
        self._ttl = ttl_seconds

    def issue(self) -> str:
        issued = str(int(time.time()))
        nonce = secrets.token_hex(12)
        payload = f"{issued}.{nonce}"
        sig = hmac.new(self._secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def verify(self, token: str) -> bool:
        parts = token.split(".")
        if len(parts) != 3:
            return False
        issued_raw, nonce, sig = parts
        if (not re.fullmatch(r"[0-9]{1,20}", issued_raw)
                or not re.fullmatch(r"[0-9a-f]{24}", nonce) or not _SHA256_RE.fullmatch(sig)):
            return False
        issued = int(issued_raw)
        now = int(time.time())
        if issued > now + 60 or now - issued > self._ttl:
            return False
        expected = hmac.new(
            self._secret, f"{issued_raw}.{nonce}".encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(sig, expected)


class FeedbackStore:
    """SQLite WAL-backed persistence for user feedback."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            yield conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    category TEXT NOT NULL,
                    content TEXT NOT NULL,
                    contact TEXT NOT NULL DEFAULT '',
                    app_version TEXT NOT NULL DEFAULT '',
                    os_info TEXT NOT NULL DEFAULT '',
                    pet_id TEXT NOT NULL DEFAULT '',
                    extra_info TEXT NOT NULL DEFAULT '',
                    client_ip TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'new',
                    admin_note TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_feedback_status_created "
                "ON feedback(status, created_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_feedback_category_created "
                "ON feedback(category, created_at DESC)"
            )

    def create(
        self,
        *,
        category: str,
        content: str,
        contact: str = "",
        app_version: str = "",
        os_info: str = "",
        pet_id: str = "",
        extra_info: str = "",
        client_ip: str = "",
    ) -> dict[str, Any]:
        now = _now_iso()
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO feedback (
                    created_at, updated_at, category, content, contact,
                    app_version, os_info, pet_id, extra_info, client_ip,
                    status, admin_note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', '')
                """,
                (
                    now,
                    now,
                    category,
                    content,
                    contact,
                    app_version,
                    os_info,
                    pet_id,
                    extra_info,
                    client_ip,
                ),
            )
            row_id = int(cursor.lastrowid)
        return {"id": row_id, "created_at": now}

    def list_items(
        self,
        *,
        status: str = "",
        category: str = "",
        query: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if status and status in VALID_STATUSES:
            clauses.append("status = ?")
            params.append(status)
        if category and category in VALID_CATEGORIES:
            clauses.append("category = ?")
            params.append(category)
        if query:
            like = f"%{query}%"
            clauses.append(
                "(content LIKE ? OR contact LIKE ? OR admin_note LIKE ? OR pet_id LIKE ? OR app_version LIKE ?)"
            )
            params.extend([like, like, like, like, like])
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._lock, self._connect() as conn:
            total = int(
                conn.execute(f"SELECT COUNT(*) FROM feedback {where_sql}", params).fetchone()[0]
            )
            rows = conn.execute(
                f"""
                SELECT id, created_at, updated_at, category, content, contact,
                       app_version, os_info, pet_id, extra_info, client_ip,
                       status, admin_note
                FROM feedback
                {where_sql}
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            counts = {name: 0 for name in ("all", "new", "in_progress", "resolved", "ignored")}
            for row in conn.execute("SELECT status, COUNT(*) AS cnt FROM feedback GROUP BY status"):
                st = str(row["status"])
                cnt = int(row["cnt"])
                if st in counts:
                    counts[st] = cnt
                counts["all"] += cnt

        return {
            "total": total,
            "counts": counts,
            "items": [dict(row) for row in rows],
        }

    def update(
        self,
        feedback_id: int,
        *,
        status: str | None = None,
        admin_note: str | None = None,
    ) -> dict[str, Any] | None:
        now = _now_iso()
        with self._lock, self._connect() as conn:
            existing = conn.execute("SELECT * FROM feedback WHERE id = ?", (feedback_id,)).fetchone()
            if existing is None:
                return None
            new_status = existing["status"] if status is None else status
            new_note = existing["admin_note"] if admin_note is None else admin_note
            conn.execute(
                "UPDATE feedback SET status = ?, admin_note = ?, updated_at = ? WHERE id = ?",
                (new_status, new_note, now, feedback_id),
            )
            updated = conn.execute("SELECT * FROM feedback WHERE id = ?", (feedback_id,)).fetchone()
            return dict(updated) if updated is not None else None

    def export_csv(self) -> bytes:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, created_at, updated_at, status, category, app_version,
                       pet_id, os_info, contact, content, admin_note, client_ip, extra_info
                FROM feedback
                ORDER BY id DESC
                """
            ).fetchall()
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        headers = [
            "id",
            "created_at",
            "updated_at",
            "status",
            "category",
            "app_version",
            "pet_id",
            "os_info",
            "contact",
            "content",
            "admin_note",
            "client_ip",
            "extra_info",
        ]
        writer.writerow(headers)
        for row in rows:
            writer.writerow([_safe_csv_cell(row[col]) for col in headers])
        return ("\ufeff" + buffer.getvalue()).encode("utf-8")


@dataclass(frozen=True)
class _ReleaseFiles:
    digest: str
    body: bytes
    sizes: dict[str, int]


class ReleaseStore:
    """Publish an atomic active snapshot and retain one previous release."""

    _ORPHAN_GRACE_SECONDS = 24 * 3600

    def __init__(self, releases_dir: Path, initial_version: str = "3.0.0") -> None:
        self.releases_dir = Path(releases_dir)
        self.releases_dir.mkdir(parents=True, exist_ok=True)
        if not stat.S_ISDIR(_path_mode(self.releases_dir)):
            raise ValueError("发布目录不能是链接")
        self._legacy_objects_dir = self.releases_dir / "objects"
        self._cas_dir = self.releases_dir / "cas"
        self.objects_dir = self._cas_dir / "objects"
        self._files_dir = self.releases_dir / "file-manifests"
        self._pending_dir = self.releases_dir / "pending"
        self._pending_installers = self._pending_dir / "installers"
        for directory in (self._cas_dir, self.objects_dir, self._files_dir, self._pending_dir, self._pending_installers):
            directory.mkdir(exist_ok=True)
            if not stat.S_ISDIR(_path_mode(directory)):
                raise ValueError("发布目录不能是链接")
        self.initial_version = initial_version
        self._lock = threading.RLock()
        self._staged_installers: dict[str, tuple[str, int]] = {}
        self._object_leases: dict[str, float] = {}
        self._gc_retry: set[Path] = set()
        published = self._read_json(self.manifest_path)
        latest = published or {}
        previous = latest.pop("_previous", None)
        self._previous = previous if isinstance(previous, dict) else {}
        self._files = self._load_release_files(latest, allow_legacy=bool(published and "version" in published))
        self._previous_files = self._load_release_files(self._previous)
        latest.pop("_files_digest", None)
        self._latest = self.default_manifest() | latest
        self._cas_objects_available = self._files_available(self._files)

    @property
    def files_path(self) -> Path:
        if self._files is not None:
            path = self._files_dir / f"{self._files.digest}.json"
            if path.is_file():
                return path
        return self.releases_dir / "files.json"

    @property
    def manifest_path(self) -> Path:
        return self.releases_dir / "latest.json"

    def default_manifest(self) -> dict[str, Any]:
        return {
            "version": self.initial_version,
            "published_at": "",
            "mandatory": False,
            "min_supported_version": self.initial_version,
            "notes": "当前已是最新稳定版本。",
            "download_url": "",
            "sha256": "",
            "size_bytes": 0,
            "filename": "",
        }

    def get_manifest(self, public_base_url: str) -> dict[str, Any]:
        with self._lock:
            manifest = self._latest.copy()
            manifest.update(
                delta_available=False,
                cas_objects_available=self._cas_objects_available,
                files_manifest_url="/api/v1/update/files",
                cas_objects_url_template="/api/v1/update/objects/{sha256}",
            )

        filename = str(manifest.get("filename", "") or "").strip()
        download_url = str(manifest.get("download_url", "") or "").strip()
        if filename and _is_safe_filename(filename):
            if not download_url:
                download_url = f"{public_base_url}/downloads/{filename}"
            elif download_url.startswith("/"):
                download_url = f"{public_base_url}{download_url}"
        manifest["download_url"] = download_url
        return manifest

    def _object_path(self, digest: str, *, for_write: bool = False) -> Path:
        if (not _SHA256_RE.fullmatch(digest) or not stat.S_ISDIR(_path_mode(self._cas_dir))
                or not stat.S_ISDIR(_path_mode(self.objects_dir))):
            raise ValueError("对象路径无效")
        shard = self.objects_dir / digest[:2]
        if for_write:
            shard.mkdir(exist_ok=True)
        if stat.S_ISDIR(_path_mode(shard)):
            target = shard / digest
            if for_write or stat.S_ISREG(_path_mode(target)):
                return target
        elif for_write or shard.is_symlink() or shard.is_junction():
            raise ValueError("对象目录不能是链接")
        if stat.S_ISDIR(_path_mode(self._legacy_objects_dir)):
            return self._legacy_objects_dir / digest
        return shard / digest

    def _object_present(self, digest: str, size: int | None = None) -> bool:
        path = self._object_path(digest)
        return stat.S_ISREG(_path_mode(path)) and (size is None or path.stat().st_size == size)

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any] | None:
        try:
            value = json.loads(path.read_bytes()) if stat.S_ISREG(_path_mode(path)) else None
            return value if isinstance(value, dict) else None
        except (OSError, ValueError):
            return None

    def _load_files(self, path: Path, version: str | None, expected_digest: str = "") -> _ReleaseFiles | None:
        try:
            manifest = self._read_json(path)
            if manifest is None or (version is not None and manifest.get("version") != version):
                return None
            files = manifest["files"]
            if not isinstance(files, list) or not files:
                return None
            body = _serialize_release_files(manifest)
            digest = hashlib.sha256(body).hexdigest()
            if expected_digest and digest != expected_digest:
                return None
            sizes: dict[str, int] = {}
            for entry in files:
                sha256, size = entry["sha256"], entry["size"]
                if (not _SHA256_RE.fullmatch(sha256) or type(size) is not int or size < 0
                        or sizes.setdefault(sha256, size) != size):
                    return None
            return _ReleaseFiles(digest, body, sizes)
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def _load_release_files(self, manifest: dict[str, Any], *, allow_legacy: bool = False) -> _ReleaseFiles | None:
        version = manifest.get("version", self.initial_version)
        digest = manifest.get("_files_digest")
        if isinstance(digest, str) and _SHA256_RE.fullmatch(digest):
            return self._load_files(self._files_dir / f"{digest}.json", version, digest)
        if allow_legacy and "_files_digest" not in manifest:
            return self._load_files(self.releases_dir / "files.json", version, manifest.get("files_manifest_sha256", ""))
        return None

    def _files_available(self, files: _ReleaseFiles | None) -> bool:
        try:
            return files is not None and all(self._object_present(digest, size) for digest, size in files.sizes.items())
        except (OSError, ValueError):
            return False

    def _staged_files_path(self, version: str) -> Path:
        return self._pending_dir / f"{hashlib.sha256(version.encode()).hexdigest()}.json"

    @staticmethod
    def _atomic_write(path: Path, body: bytes) -> None:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(body)
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def current_files_bytes(self) -> bytes | None:
        with self._lock:
            return self._files.body if self._cas_objects_available and self._files is not None else None

    def current_files(self) -> dict[str, Any] | None:
        body = self.current_files_bytes()
        return json.loads(body) if body is not None else None

    def missing_objects(self, hashes: list[str]) -> list[str]:
        with self._lock:
            missing = []
            now = time.monotonic()
            for digest in hashes:
                if self._object_present(digest):
                    self._object_leases[digest] = now
                else:
                    missing.append(digest)
            return missing

    def save_object(self, digest: str, stream: Any, length: int, limit: int) -> None:
        self._object_path(digest)
        if not 0 <= length <= limit:
            raise OverflowError("上传文件超过大小限制")
        tmp_path = None
        hasher = hashlib.sha256()
        try:
            # Keep in-flight uploads outside the immutable object namespace.
            with tempfile.NamedTemporaryFile(dir=self.releases_dir, suffix=".tmp", delete=False) as temp:
                tmp_path = Path(temp.name)
                remaining = length
                while remaining:
                    chunk = stream.read(min(remaining, STREAM_CHUNK_BYTES))
                    if not chunk:
                        raise ValueError("上传数据不完整")
                    hasher.update(chunk)
                    temp.write(chunk)
                    remaining -= len(chunk)
            if not hmac.compare_digest(hasher.hexdigest(), digest):
                raise ValueError("对象 SHA-256 校验失败")
            with self._lock:
                self._object_leases[digest] = time.monotonic()
                if not self._object_present(digest, length):
                    target = self._object_path(digest, for_write=True)
                    if target.is_symlink() or target.is_junction():
                        raise ValueError("对象路径不能是链接")
                    tmp_path.replace(target)
                if not self._cas_objects_available and self._files is not None and digest in self._files.sizes:
                    self._cas_objects_available = self._files_available(self._files)
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def save_files(self, payload: dict[str, Any]) -> dict[str, Any]:
        version, entries = payload.get("version"), payload.get("files")
        if (not isinstance(version, str) or not version.strip() or len(version) > 40
                or version != version.strip() or any(0xD800 <= ord(char) <= 0xDFFF for char in version)
                or not isinstance(entries, list)
                or not 1 <= len(entries) <= MAX_RELEASE_FILES):
            raise ValueError("文件清单格式无效")
        files = []
        paths: set[tuple[str, ...]] = set()
        directories: dict[tuple[str, ...], tuple[str, ...]] = {}
        sizes: dict[str, int] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("文件清单条目无效")
            parts = _release_path_parts(entry.get("path"))
            key = tuple(part.casefold() for part in parts)
            if key in paths:
                raise ValueError("文件路径重复")
            paths.add(key)
            for index in range(1, len(parts)):
                parent = tuple(parts[:index])
                if directories.setdefault(key[:index], parent) != parent:
                    raise ValueError("目录大小写冲突")
            digest, size = entry.get("sha256"), entry.get("size")
            if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest.lower()) or type(size) is not int or size < 0:
                raise ValueError("文件 SHA-256 或大小无效")
            digest = digest.lower()
            if sizes.setdefault(digest, size) != size:
                raise ValueError("同一对象的大小不一致")
            files.append({"path": entry["path"], "sha256": digest, "size": size})
        if paths.intersection(directories):
            raise ValueError("文件和目录路径冲突")
        manifest = {"version": version, "total_bytes": sum(item["size"] for item in files), "files": files}
        with self._lock:
            for digest, size in sizes.items():
                if not self._object_present(digest, size):
                    raise ValueError(f"对象缺失或大小不匹配：{digest}")
            self._atomic_write(self._staged_files_path(version), _serialize_release_files(manifest))
            for digest in sizes:
                self._object_leases.pop(digest, None)
        return manifest

    def resolve_object(self, digest: str) -> Path | None:
        if not _SHA256_RE.fullmatch(digest):
            return None
        with self._lock:
            for files in (self._files, self._previous_files):
                if files is not None and digest in files.sizes:
                    try:
                        if self._object_present(digest, files.sizes[digest]):
                            return self._object_path(digest)
                    except (OSError, ValueError):
                        pass
                    if files is self._files:
                        self._cas_objects_available = False
        return None

    def open_object(self, digest: str) -> BinaryIO | None:
        with self._lock:
            path = self.resolve_object(digest)
            try:
                return path.open("rb") if path is not None else None
            except FileNotFoundError:
                if self._files is not None and digest in self._files.sizes:
                    self._cas_objects_available = False
                return None

    def list_files(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        with self._lock:
            paths = {entry.name: entry for entry in self._pending_installers.iterdir()}
            paths.update((entry.name, entry) for entry in self.releases_dir.iterdir())
            for entry in sorted(paths.values(), key=lambda p: p.name):
                if (not stat.S_ISREG(_path_mode(entry)) or entry.name.lower() in {"latest.json", "files.json"}
                        or entry.suffix.lower() == ".tmp"):
                    continue
                info = entry.stat()
                items.append(
                    {
                        "filename": entry.name,
                        "size_bytes": info.st_size,
                        "modified_at": datetime.fromtimestamp(info.st_mtime, _TZ_SHANGHAI).isoformat(
                            timespec="seconds"
                        ),
                    }
                )
        return items

    def resolve_download(self, filename: str) -> Path | None:
        if not _is_safe_filename(filename) or filename.lower() in {"latest.json", "files.json", "objects", "cas", "pending"}:
            return None
        candidate = self.releases_dir / filename
        return candidate if stat.S_ISREG(_path_mode(candidate)) else None

    def open_download(self, filename: str) -> BinaryIO | None:
        with self._lock:
            path = self.resolve_download(filename)
            try:
                return path.open("rb") if path is not None and path not in self._gc_retry else None
            except FileNotFoundError:
                return None

    def save_upload_stream(
        self, filename: str, rfile: Any, content_length: int, max_bytes: int
    ) -> dict[str, Any]:
        if not _is_safe_filename(filename) or filename.lower() in {"latest.json", "files.json", "objects", "cas", "pending"}:
            raise ValueError("非法的文件名")
        if content_length <= 0:
            raise ValueError("上传文件不能为空")
        if content_length > max_bytes:
            raise OverflowError("上传文件超过大小限制")

        hasher = hashlib.sha256()
        written = 0
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self._pending_installers,
                prefix=".installer.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                remaining = content_length
                while remaining > 0:
                    chunk = rfile.read(min(STREAM_CHUNK_BYTES, remaining))
                    if not chunk:
                        break
                    tmp_file.write(chunk)
                    hasher.update(chunk)
                    written += len(chunk)
                    remaining -= len(chunk)
            if written != content_length:
                raise ValueError("上传数据不完整，连接提前中断")
            digest = hasher.hexdigest()
            target = self._pending_installers / filename
            with self._lock:
                if target.is_symlink() or target.is_junction():
                    raise ValueError("安装包路径不能是链接")
                tmp_path.replace(target)
                tmp_path = None
                self._staged_installers[os.path.normcase(filename)] = digest, written
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
        return {
            "filename": filename,
            "sha256": digest,
            "size_bytes": written,
        }

    def save_metadata(self, payload: dict[str, Any], public_base_url: str) -> dict[str, Any]:
        version = str(payload.get("version", "") or "").strip()
        if not version or len(version) > 40 or any(0xD800 <= ord(char) <= 0xDFFF for char in version):
            raise ValueError("版本号不能为空且不能超过 40 个字符")
        notes = str(payload.get("notes", "") or "").strip()
        if len(notes) > 10000:
            raise ValueError("更新日志过长")
        mandatory = bool(payload.get("mandatory", False))
        min_supported = str(payload.get("min_supported_version", "3.0.0") or "3.0.0").strip()[:40]
        filename = str(payload.get("filename", "") or "").strip()
        download_url = str(payload.get("download_url", "") or "").strip()
        sha256_hex = str(payload.get("sha256", "") or "").strip().lower()
        size_bytes = _metadata_int(payload, "size_bytes", 0)
        if sha256_hex and not _SHA256_RE.fullmatch(sha256_hex):
            raise ValueError("安装包 SHA-256 无效")

        if filename:
            if not _is_safe_filename(filename) or filename.lower() in {"latest.json", "files.json", "objects", "cas", "pending"}:
                raise ValueError("安装包文件名包含非法字符")
            if not download_url:
                download_url = f"/downloads/{filename}"
        if download_url and not (
            download_url.startswith("http://")
            or download_url.startswith("https://")
            or download_url.startswith("/")
        ):
            raise ValueError("下载地址必须为 http://、https:// 或站内路径")

        manifest = {
            "version": version,
            "published_at": str(payload.get("published_at") or _now_iso()),
            "mandatory": mandatory,
            "min_supported_version": min_supported,
            "notes": notes,
            "download_url": download_url,
            "sha256": sha256_hex,
            "size_bytes": max(0, size_bytes),
            "filename": filename,
        }
        for field in ("product", "signature", "signature_key_id", "files_manifest_sha256"):
            if field in payload:
                value = payload[field]
                if not isinstance(value, str):
                    raise ValueError(f"{field} 必须为字符串")
                manifest[field] = value
        if "format_version" in payload:
            if type(payload["format_version"]) is not int or payload["format_version"] != 1:
                raise ValueError("签名清单格式版本无效")
            manifest["format_version"] = payload["format_version"]
        signing_fields = ("product", "format_version", "signature", "signature_key_id")
        release_fields = ("version", "min_supported_version", "mandatory", "filename", "sha256", "size_bytes")
        with self._lock:
            staged_installer = self._check_installer(manifest)
            # The admin editor supplies release fields but does not submit the signature.
            if not any(field in payload for field in signing_fields):
                previous_digest = self._latest.get("files_manifest_sha256")
                if (manifest.get("files_manifest_sha256", previous_digest) == previous_digest
                        and all(manifest[field] == self._latest[field] for field in release_fields)):
                    for field in (*signing_fields, "files_manifest_sha256"):
                        if field in self._latest:
                            manifest[field] = self._latest[field]

            expected_digest = manifest.get("files_manifest_sha256", "")
            same_version = version == self._latest["version"]
            staged_files = self._staged_files_path(version)
            pending = self._load_files(staged_files, version)
            if (same_version and self._files is not None and
                    (expected_digest == self._files.digest or not expected_digest and pending is None)):
                files = self._files
            else:
                files = pending
            if expected_digest and (files is None or files.digest != expected_digest):
                raise ValueError("发布文件清单缺失或 SHA-256 不匹配")
            if files is not None and not self._files_available(files):
                raise ValueError("发布文件清单引用了缺失或大小不匹配的对象")

            for snapshot in (files, self._files):
                if snapshot is not None:
                    path = self._files_dir / f"{snapshot.digest}.json"
                    if not stat.S_ISREG(_path_mode(path)):
                        self._atomic_write(path, snapshot.body)

            previous, previous_files = self._previous, self._previous_files
            release_identity = ("version", "filename", "sha256", "size_bytes")
            if files != self._files or any(manifest[field] != self._latest[field] for field in release_identity):
                previous, previous_files = self._latest, self._files
            stored = {
                **manifest,
                "_files_digest": files.digest if files is not None else "",
                "_previous": {
                    "version": previous.get("version", ""),
                    "filename": previous.get("filename", ""),
                    "_files_digest": previous_files.digest if previous_files is not None else "",
                },
            }
            installed = None
            try:
                if staged_installer is not None and self.resolve_download(filename) is None:
                    target = self.releases_dir / filename
                    os.link(staged_installer, target)
                    installed = target
                self._atomic_write(self.manifest_path, _serialize_release_files(stored))
            except BaseException:
                if installed is not None:
                    self._discard_release_file(installed)
                raise

            expired, expired_files = self._previous, self._previous_files
            self._latest, self._files, self._cas_objects_available = manifest, files, files is not None
            self._previous, self._previous_files = previous, previous_files
            if staged_installer is not None:
                self._discard_release_file(staged_installer)
                self._staged_installers.pop(os.path.normcase(filename), None)
            if pending is not None and pending == files:
                self._discard_release_file(staged_files)
            try:
                self._prune_release(expired, expired_files)
            except OSError:
                _LOGGER.debug("Could not complete release garbage collection", exc_info=True)
            return self.get_manifest(public_base_url)

    def _check_installer(self, manifest: dict[str, Any]) -> Path | None:
        filename, url = manifest["filename"], manifest["download_url"]
        if not filename and url.startswith("/downloads/"):
            raise ValueError("本地安装包缺少文件名")
        if not filename:
            return None
        path = self.resolve_download(filename)
        target = self.releases_dir / filename
        if path is None and (target.exists() or target.is_symlink() or target.is_junction()):
            raise ValueError("安装包路径不能是链接或目录")
        pending = self._pending_installers / filename
        has_pending = stat.S_ISREG(_path_mode(pending))
        digest, size = manifest["sha256"], manifest["size_bytes"]
        if path is None and not has_pending:
            if url.startswith(("http://", "https://")):
                return None
            raise ValueError("安装包不存在")
        if has_pending:
            pending_digest, pending_size = self._staged_installers.get(os.path.normcase(filename)) or self._installer_info(pending)
        if path is not None:
            current_digest, current_size = self._installer_info(path)
            if has_pending and (pending_digest, pending_size) != (current_digest, current_size):
                if digest != current_digest:
                    raise ValueError("安装包文件名已使用，请为新安装包使用不同文件名")
                has_pending = False
        else:
            current_digest, current_size = pending_digest, pending_size
        if (digest and digest != current_digest) or (size and size != current_size):
            raise ValueError("安装包 SHA-256 或大小不匹配")
        manifest.update(sha256=current_digest, size_bytes=current_size)
        return pending if has_pending else None

    def _installer_info(self, path: Path) -> tuple[str, int]:
        size = path.stat().st_size
        digest = self._latest["sha256"]
        if (path.parent == self.releases_dir and path.name == self._latest["filename"]
                and size == self._latest["size_bytes"] and isinstance(digest, str) and _SHA256_RE.fullmatch(digest)):
            return digest, size
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest(), size

    @staticmethod
    def _discard_release_file(path: Path) -> bool:
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError:
            _LOGGER.debug("Could not remove obsolete release file: %s", path)
            return False

    def _prune_release(self, expired: dict[str, Any], expired_files: _ReleaseFiles | None) -> None:
        retained = {str(self._latest["filename"]).casefold(), str(self._previous.get("filename", "")).casefold()}
        candidates = self._gc_retry.copy()
        filename = expired.get("filename", "")
        if isinstance(filename, str) and _is_safe_filename(filename) and filename.casefold() not in retained:
            path = self.resolve_download(filename)
            if path is not None:
                candidates.add(path)

        # A publisher may have checked for an object before staging its catalog.
        # Protect these objects and fresh uploads during concurrent publication.
        lease_cutoff = time.monotonic() - self._ORPHAN_GRACE_SECONDS
        self._object_leases = {digest: seen for digest, seen in self._object_leases.items() if seen >= lease_cutoff}
        retained_objects = set(self._object_leases)
        retained_manifests: set[str] = set()
        for files in (self._files, self._previous_files):
            if files is not None:
                retained_manifests.add(f"{files.digest}.json")
                retained_objects.update(files.sizes)
        for path in self._pending_dir.glob("*.json"):
            files = self._load_files(path, None)
            if files is not None:
                retained_objects.update(files.sizes)

        expired_objects = expired_files.sizes.keys() if expired_files is not None else set()
        orphan_cutoff = time.time() - self._ORPHAN_GRACE_SECONDS
        shards = (
            shard for shard in self.objects_dir.iterdir()
            if re.fullmatch(r"[0-9a-f]{2}", shard.name) and stat.S_ISDIR(_path_mode(shard))
        )
        for directory in (*shards, self._legacy_objects_dir):
            if not stat.S_ISDIR(_path_mode(directory)):
                continue
            for path in directory.iterdir():
                digest = path.name
                if not _SHA256_RE.fullmatch(digest) or digest in retained_objects or not stat.S_ISREG(_path_mode(path)):
                    continue
                if digest in expired_objects or path.stat().st_mtime < orphan_cutoff:
                    candidates.add(path)
        if expired_files is not None:
            candidates.add(self._files_dir / f"{expired_files.digest}.json")

        self._gc_retry.clear()
        for path in candidates:
            if path.parent == self.releases_dir and path.name.casefold() in retained:
                continue
            if path.parent == self._files_dir and path.name in retained_manifests:
                continue
            if path.name in retained_objects:
                continue
            if not self._discard_release_file(path):
                self._gc_retry.add(path)


class _LegacyPackStore:
    """Keep unpublished pack uploads separate from the live catalog and archives."""

    def __init__(self, directory: Path, download_prefix: str, *, zip_only: bool = True) -> None:
        self.directory = Path(directory)
        self.pending_dir = self.directory / "pending"
        self.pending_dir.mkdir(parents=True, exist_ok=True)
        self._download_prefix = download_prefix
        self._zip_only = zip_only
        self._lock = threading.Lock()

    @property
    def manifest_path(self) -> Path:
        return self.directory / "manifest.json"

    def _valid_filename(self, filename: str) -> bool:
        return (
            _SAFE_FILENAME_RE.fullmatch(filename) is not None
            and ".." not in filename
            and not filename.endswith(".")
            and not _WINDOWS_DEVICE_RE.match(filename)
            and filename.lower() not in {"manifest.json", "pending"}
            and not filename.lower().endswith(".tmp")
            and (not self._zip_only or filename.lower().endswith(".zip"))
        )

    def _read_raw_packs(self) -> list[dict[str, Any]]:
        if not self.manifest_path.is_file():
            return []
        try:
            raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        packs = raw.get("packs") if isinstance(raw, dict) else None
        return [item for item in packs if isinstance(item, dict)] if isinstance(packs, list) else []

    def _write_raw_packs(self, packs: list[dict[str, Any]]) -> None:
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.directory,
                prefix=".manifest.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                json.dump({"packs": packs}, tmp_file, ensure_ascii=False, indent=2)
                tmp_file.write("\n")
            tmp_path.replace(self.manifest_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def get_catalog(self, public_base_url: str) -> list[dict[str, Any]]:
        with self._lock:
            packs = self._read_raw_packs()
        resolved: list[dict[str, Any]] = []
        for entry in packs:
            item = dict(entry)
            filename = str(item.get("filename", "") or "").strip()
            download_url = str(item.get("download_url", "") or "").strip()
            if filename and _is_safe_filename(filename):
                if not download_url:
                    download_url = f"{public_base_url}{self._download_prefix}{filename}"
                elif download_url.startswith("/"):
                    download_url = f"{public_base_url}{download_url}"
            item["download_url"] = download_url
            resolved.append(item)
        return resolved

    def list_files(self) -> list[dict[str, Any]]:
        items: dict[str, dict[str, Any]] = {}
        with self._lock:
            for directory in (self.directory, self.pending_dir):
                for entry in directory.iterdir():
                    if not self._valid_filename(entry.name) or not stat.S_ISREG(_path_mode(entry)):
                        continue
                    info = entry.stat()
                    items[entry.name] = {
                        "filename": entry.name,
                        "size_bytes": info.st_size,
                        "modified_at": datetime.fromtimestamp(info.st_mtime, _TZ_SHANGHAI).isoformat(
                            timespec="seconds"
                        ),
                    }
        return [items[filename] for filename in sorted(items)]

    def resolve_download(self, filename: str) -> Path | None:
        if not self._valid_filename(filename):
            return None
        path = self.directory / filename
        return path if stat.S_ISREG(_path_mode(path)) else None

    def open_download(self, filename: str) -> BinaryIO | None:
        with self._lock:
            path = self.resolve_download(filename)
            return path.open("rb") if path is not None else None

    def save_upload_stream(
        self, filename: str, rfile: Any, content_length: int, max_bytes: int, *, validate_archive: bool = False,
    ) -> dict[str, Any]:
        if not self._valid_filename(filename):
            raise ValueError("非法的文件名")
        if content_length <= 0:
            raise ValueError("上传文件不能为空")
        if content_length > max_bytes:
            raise OverflowError("上传文件超过大小限制")

        hasher = hashlib.sha256()
        written = 0
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self.pending_dir,
                prefix=".upload.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                remaining = content_length
                while remaining > 0:
                    chunk = rfile.read(min(STREAM_CHUNK_BYTES, remaining))
                    if not chunk:
                        break
                    tmp_file.write(chunk)
                    hasher.update(chunk)
                    written += len(chunk)
                    remaining -= len(chunk)
            if written != content_length:
                raise ValueError("上传数据不完整，连接提前中断")
            if validate_archive:
                with tmp_path.open("rb") as handle:
                    self._archive_metadata(handle, written)
            target = self.pending_dir / filename
            with self._lock:
                tmp_path.replace(target)
                tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
        return {
            "filename": filename,
            "sha256": hasher.hexdigest(),
            "size_bytes": written,
        }

    def _archive_metadata(self, handle: BinaryIO, size_bytes: int) -> dict[str, int]:
        return {}

    def _publish_pack(self, entry: dict[str, Any], packs: list[dict[str, Any]]) -> None:
        filename = entry["filename"]
        pending = self.pending_dir / filename
        target = self.directory / filename
        staged = stat.S_ISREG(_path_mode(pending))
        source = pending if staged else self.resolve_download(filename)
        if source is None:
            raise ValueError(f"文件不存在：{filename}")
        with source.open("rb") as handle:
            size_bytes = os.fstat(handle.fileno()).st_size
            if size_bytes <= 0:
                raise ValueError(f"文件大小无效：{filename}")
            metadata = self._archive_metadata(handle, size_bytes)
            handle.seek(0)
            sha256_hex = hashlib.file_digest(handle, "sha256").hexdigest()
        if entry["sha256"] and entry["sha256"] != sha256_hex:
            raise ValueError(f"文件 SHA-256 不匹配：{filename}")
        entry.update(sha256=sha256_hex, size_bytes=size_bytes, **metadata)

        if not staged:
            self._write_raw_packs(packs)
            return
        normalized_filename = os.path.normcase(filename)
        if any(
            os.path.normcase(str(other.get("filename", "")).strip()) == normalized_filename
            for other in packs if other is not entry
        ):
            raise ValueError("上传文件名已由其他资源包使用")

        rollback: Path | None = None
        backup: Path | None = None
        promoted = False
        try:
            if target.exists():
                if not stat.S_ISREG(_path_mode(target)):
                    raise ValueError(f"无效的发布路径：{filename}")
                rollback = Path(tempfile.mkdtemp(dir=self.pending_dir, prefix=".rollback."))
                backup = rollback / filename
                os.link(target, backup)
            pending.replace(target)
            promoted = True
            self._write_raw_packs(packs)
        except (OSError, ValueError, TypeError):
            try:
                if promoted:
                    target.replace(pending)
                if backup is not None and backup.exists():
                    if promoted:
                        backup.replace(target)
                    else:
                        backup.unlink()
                if rollback is not None:
                    rollback.rmdir()
            except OSError:
                _LOGGER.exception("Could not restore pack %s from %s", filename, rollback)
            raise
        if backup is not None and rollback is not None:
            try:
                backup.unlink()
                rollback.rmdir()
            except OSError:
                _LOGGER.warning("Could not remove pack rollback directory: %s", rollback)

    def _prune(self, packs: list[dict[str, Any]]) -> None:
        keep = {os.path.normcase(str(pack.get("filename", "")).strip()) for pack in packs}
        for path in self.directory.iterdir():
            if (
                path.name.lower() != "manifest.json"
                and not path.name.lower().endswith(".tmp")
                and os.path.normcase(path.name) not in keep
                and stat.S_ISREG(_path_mode(path))
            ):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    _LOGGER.warning("Could not prune legacy pack file: %s", path)


class HdPackStore(_LegacyPackStore):
    """Manage optional HD pet packs under <data_dir>/hd_packs."""

    def __init__(self, hd_dir: Path) -> None:
        super().__init__(hd_dir, "/downloads/hd-packs/", zip_only=False)
        self.hd_dir = self.directory

    def upsert_pack(self, payload: dict[str, Any], public_base_url: str) -> list[dict[str, Any]]:
        pet_id = str(payload.get("pet_id", "") or "").strip()
        if not _SAFE_PET_ID_RE.match(pet_id):
            raise ValueError("无效的 pet_id")
        display_name = str(payload.get("display_name", pet_id) or pet_id).strip()[:80]
        version = str(payload.get("version", "1.0.0") or "1.0.0").strip()[:40]
        fps = max(1, min(120, _metadata_int(payload, "fps", 24) or 24))
        resolution = str(payload.get("resolution", "") or "").strip()[:80]
        pixel_ratio = max(1.0, min(4.0, _metadata_float(payload, "pixel_ratio", 2.0) or 2.0))
        description = str(payload.get("description", "") or "").strip()[:500]
        filename = str(payload.get("filename", "") or "").strip()
        if not self._valid_filename(filename):
            raise ValueError("高清资源包文件名非法")
        sha256_hex = str(payload.get("sha256", "") or "").strip().lower()
        _metadata_int(payload, "size_bytes", 0)

        entry = {
            "pet_id": pet_id,
            "display_name": display_name,
            "version": version,
            "fps": fps,
            "resolution": resolution,
            "pixel_ratio": pixel_ratio,
            "description": description,
            "filename": filename,
            "download_url": f"/downloads/hd-packs/{filename}",
            "sha256": sha256_hex,
            "updated_at": str(payload.get("updated_at") or _now_iso()),
        }
        with self._lock:
            packs = [p for p in self._read_raw_packs() if str(p.get("pet_id", "")) != pet_id]
            packs.append(entry)
            packs.sort(key=lambda item: str(item.get("pet_id", "")))
            self._publish_pack(entry, packs)
            self._prune(packs)
        return self.get_catalog(public_base_url)

    def delete_pack(self, pet_id: str, public_base_url: str) -> list[dict[str, Any]]:
        with self._lock:
            packs = self._read_raw_packs()
            kept = [p for p in packs if str(p.get("pet_id", "")) != pet_id]
            self._write_raw_packs(kept)
            self._prune(kept)
        return self.get_catalog(public_base_url)


class PetStore:
    """Publish pet metadata and assets independently of the legacy HD catalog."""

    def __init__(self, store_dir: Path, hd_packs: HdPackStore | None = None) -> None:
        self.store_dir = store_dir
        self.previews_dir = store_dir / "previews"
        self.uploads_dir = store_dir / ".uploads"
        self.previews_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(exist_ok=True)
        self.hd_packs = hd_packs
        self._lock = threading.Lock()

    @staticmethod
    def _asset_name(filename: str, *, preview: bool) -> bool:
        extensions = _PET_PREVIEW_TYPES if preview else {".zip"}
        return (
            ".." not in filename
            and _SAFE_FILENAME_RE.fullmatch(filename) is not None
            and not _WINDOWS_DEVICE_RE.match(filename)
            and Path(filename).suffix.lower() in extensions
        )

    @staticmethod
    def _field(data: dict[str, Any], key: str, limit: int, default: str = "") -> str:
        value = data.get(key, default)
        if not isinstance(value, str):
            raise ValueError(f"{key} 必须是文本")
        value = value.strip()
        if len(value) > limit or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise ValueError(f"无效的 {key}")
        return value

    def _read_pets(self) -> list[dict[str, Any]]:
        try:
            raw = json.loads((self.store_dir / "manifest.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        if not isinstance(raw, dict) or not isinstance(raw.get("pets"), list):
            raise ValueError("灵伴商店清单无效")
        return raw["pets"]

    def _write_pets(self, pets: list[dict[str, Any]]) -> None:
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.store_dir, prefix=".manifest.", delete=False
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                json.dump({"pets": pets}, tmp_file, ensure_ascii=False, indent=2)
                tmp_file.write("\n")
            tmp_path.replace(self.store_dir / "manifest.json")
            tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    @staticmethod
    def preview_url(base_url: str, filename: str, digest: str) -> str:
        return f"{base_url}/downloads/pet-store/previews/{filename}?sha256={digest}"

    def _catalog(
        self, pets: list[dict[str, Any]], base_url: str, hd_packs: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if hd_packs is None:
            hd_packs = self.hd_packs.get_catalog(base_url) if self.hd_packs is not None else []
        legacy_hd = {item.get("pet_id"): item for item in hd_packs}
        catalog = []
        for pet in pets:
            variants = {
                tier: {**variant, "download_url": f"{base_url}/downloads/pet-store/{variant['filename']}"}
                for tier, variant in pet["variants"].items()
            }
            legacy = legacy_hd.get(pet["pet_id"])
            if legacy and "hd" not in variants and not pet.get("hide_legacy_hd"):
                variants["hd"] = {
                    **{key: value for key, value in legacy.items() if key not in {"pet_id", "display_name"}},
                    "tier": "hd",
                    "label": _PET_TIER_LABELS["hd"],
                }
            preview = pet["preview_filename"]
            preview_url = self.preview_url(base_url, preview, pet["preview_sha256"]) if preview else ""
            public_pet = {key: value for key, value in pet.items() if key != "hide_legacy_hd"}
            catalog.append({**public_pet, "variants": variants, "preview_url": preview_url})
        return catalog

    def get_catalog(
        self, base_url: str, *, hd_packs: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            return self._catalog(self._read_pets(), base_url, hd_packs)

    def get_admin_catalog(self, base_url: str) -> dict[str, Any]:
        with self._lock:
            return {
                "pets": self._catalog(self._read_pets(), base_url),
                "files": self._list_files(preview=False),
                "previews": self._list_files(preview=True),
            }

    def _list_files(self, *, preview: bool) -> list[dict[str, Any]]:
        published_dir = self.previews_dir if preview else self.store_dir
        entries = {}
        for directory in (published_dir, self.uploads_dir):
            for path in directory.iterdir():
                if self._asset_name(path.name, preview=preview) and stat.S_ISREG(_path_mode(path)):
                    info = path.stat()
                    entries[path.name] = {
                        "filename": path.name,
                        "size_bytes": info.st_size,
                        "modified_at": datetime.fromtimestamp(info.st_mtime, _TZ_SHANGHAI).isoformat(
                            timespec="seconds"
                        ),
                    }
        return [entries[filename] for filename in sorted(entries)]

    def resolve_download(self, filename: str, *, preview: bool = False) -> Path | None:
        if not self._asset_name(filename, preview=preview):
            return None
        directory = self.previews_dir if preview else self.store_dir
        path = directory / filename
        return path if stat.S_ISREG(_path_mode(path)) else None

    def open_download(self, filename: str) -> BinaryIO | None:
        with self._lock:
            path = self.resolve_download(filename)
            return path.open("rb") if path is not None else None

    def read_preview(self, filename: str) -> bytes | None:
        with self._lock:
            path = self.resolve_download(filename, preview=True)
            return path.read_bytes() if path is not None else None

    def save_upload_stream(
        self, filename: str, rfile: Any, length: int, limit: int, *, preview: bool
    ) -> dict[str, Any]:
        if not self._asset_name(filename, preview=preview):
            raise ValueError("非法的文件名")
        if length <= 0:
            raise ValueError("上传文件不能为空")
        if length > limit:
            raise OverflowError("上传文件超过大小限制")

        hasher = hashlib.sha256()
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=self.uploads_dir, prefix=".upload.", delete=False
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                remaining = length
                while remaining:
                    chunk = rfile.read(min(STREAM_CHUNK_BYTES, remaining))
                    if not chunk:
                        raise ValueError("上传数据不完整，连接提前中断")
                    tmp_file.write(chunk)
                    hasher.update(chunk)
                    remaining -= len(chunk)
            with self._lock:
                tmp_path.replace(self.uploads_dir / filename)
                tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
        return {"filename": filename, "sha256": hasher.hexdigest(), "size_bytes": length}

    def _asset_info(
        self, filename: str, promotions: dict[Path, Path], *, preview: bool
    ) -> tuple[str, int]:
        if not self._asset_name(filename, preview=preview):
            raise ValueError("非法的文件名")
        staged = self.uploads_dir / filename
        if stat.S_ISREG(_path_mode(staged)):
            directory = self.previews_dir if preview else self.store_dir
            promotions[staged] = directory / filename
            path = staged
        else:
            path = self.resolve_download(filename, preview=preview)
            if path is None:
                raise ValueError(f"文件不存在：{filename}")
        with path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if size <= 0 or (preview and size > MAX_PET_PREVIEW_BYTES):
                raise ValueError(f"文件大小无效：{filename}")
            return hashlib.file_digest(handle, "sha256").hexdigest(), size

    def _validate_pet(
        self, data: dict[str, Any], promotions: dict[Path, Path]
    ) -> dict[str, Any]:
        pet_id = self._field(data, "pet_id", 64)
        if not _SAFE_PET_ID_RE.fullmatch(pet_id):
            raise ValueError("无效的 pet_id")
        display_name = self._field(data, "display_name", 80, pet_id)
        if not display_name:
            raise ValueError("display_name 不能为空")
        accent_color = self._field(data, "accent_color", 7, "#4FD1C5")
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", accent_color):
            raise ValueError("accent_color 必须采用 #RRGGBB 格式")
        sort_order = data.get("sort_order", 100)
        if type(sort_order) is not int:
            raise ValueError("sort_order 必须是整数")
        tags = data.get("tags", [])
        if not isinstance(tags, list) or len(tags) > 10:
            raise ValueError("tags 最多包含 10 个标签")
        tags = [self._field({"tag": tag}, "tag", 32) for tag in tags]
        if not all(tags):
            raise ValueError("标签不能为空")

        raw_variants = data.get("variants", {})
        if not isinstance(raw_variants, dict) or raw_variants.keys() - _PET_TIER_LABELS.keys():
            raise ValueError("variants 只接受 standard、hd 和 uhd")
        updated_at = _now_iso()
        variants = {}
        for tier, variant in raw_variants.items():
            if not isinstance(variant, dict):
                raise ValueError(f"无效的 {tier} 版本")
            fps = variant.get("fps", 60 if tier == "uhd" else 24)
            if type(fps) is not int or not 1 <= fps <= 120:
                raise ValueError("fps 必须是 1 到 120 的整数")
            pixel_ratio = variant.get("pixel_ratio", 1 if tier == "standard" else 2)
            if type(pixel_ratio) not in (int, float) or not 1 <= pixel_ratio <= 4:
                raise ValueError("pixel_ratio 必须在 1 到 4 之间")
            filename = self._field(variant, "filename", 128)
            sha256_hex, size_bytes = self._asset_info(filename, promotions, preview=False)
            version = self._field(variant, "version", 40, "1.0.0")
            if not version:
                raise ValueError("version 不能为空")
            variants[tier] = {
                "tier": tier,
                "label": self._field(variant, "label", 80, _PET_TIER_LABELS[tier]),
                "version": version,
                "fps": fps,
                "resolution": self._field(variant, "resolution", 80),
                "pixel_ratio": pixel_ratio,
                "description": self._field(variant, "description", 500),
                "filename": filename,
                "sha256": sha256_hex,
                "size_bytes": size_bytes,
                "updated_at": updated_at,
            }
        preview = self._field(data, "preview_filename", 128)
        preview_sha256 = self._asset_info(preview, promotions, preview=True)[0] if preview else ""
        return {
            "pet_id": pet_id,
            "display_name": display_name,
            "description": self._field(data, "description", 500),
            "tags": tags,
            "accent_color": accent_color,
            "sort_order": sort_order,
            "preview_filename": preview,
            "preview_sha256": preview_sha256,
            "updated_at": updated_at,
            "variants": variants,
        }

    def _publish(self, pets: list[dict[str, Any]], promotions: dict[Path, Path]) -> None:
        # Pending files are separate from the live catalog so an incomplete upload
        # cannot replace published bytes or be pruned by another pet's publication.
        if not promotions:
            self._write_pets(pets)
            return
        rollback = Path(tempfile.mkdtemp(dir=self.uploads_dir, prefix=".rollback."))
        backups = {}
        promoted = {}
        try:
            for pending, target in promotions.items():
                if target.exists():
                    backup = rollback / target.name
                    target.replace(backup)
                    backups[target] = backup
                pending.replace(target)
                promoted[target] = pending
            self._write_pets(pets)
        except OSError:
            try:
                for target, pending in promoted.items():
                    target.replace(pending)
                for target, backup in backups.items():
                    backup.replace(target)
                rollback.rmdir()
            except OSError:
                _LOGGER.exception("Could not restore pet store files from %s", rollback)
            raise
        try:
            for backup in backups.values():
                backup.unlink(missing_ok=True)
            rollback.rmdir()
        except OSError:
            _LOGGER.warning("Could not remove pet store rollback directory: %s", rollback)

    def _prune(self, pets: list[dict[str, Any]]) -> None:
        for preview, directory, keep in (
            (False, self.store_dir, {v["filename"] for p in pets for v in p["variants"].values()}),
            (True, self.previews_dir, {p["preview_filename"] for p in pets}),
        ):
            keep = {os.path.normcase(filename) for filename in keep}
            for path in directory.iterdir():
                if (
                    self._asset_name(path.name, preview=preview)
                    and os.path.normcase(path.name) not in keep
                    and stat.S_ISREG(_path_mode(path))
                ):
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        _LOGGER.warning("Could not prune pet store file: %s", path)

    def upsert_pet(self, data: dict[str, Any], base_url: str) -> list[dict[str, Any]]:
        promotions: dict[Path, Path] = {}
        with self._lock:
            pet = self._validate_pet(data, promotions)
            pets = self._read_pets()
            previous = next((p for p in pets if p["pet_id"] == pet["pet_id"]), None)
            if previous is not None:
                pet["variants"] = {**previous["variants"], **pet["variants"]}
                if previous.get("hide_legacy_hd") and "hd" not in pet["variants"]:
                    pet["hide_legacy_hd"] = True
                pets.remove(previous)
            filenames = {os.path.normcase(v["filename"]) for v in pet["variants"].values()}
            if len(filenames) != len(pet["variants"]):
                raise ValueError("不同版本必须使用各自的 ZIP 文件名")
            referenced = {p["preview_filename"] for p in pets}
            referenced.update(v["filename"] for p in pets for v in p["variants"].values())
            referenced = {os.path.normcase(filename) for filename in referenced}
            if any(os.path.normcase(target.name) in referenced for target in promotions.values()):
                raise ValueError("上传文件名已由其他灵伴使用")
            pets.append(pet)
            pets.sort(key=lambda p: (p["sort_order"], p["pet_id"]))
            self._publish(pets, promotions)
            self._prune(pets)
            return self._catalog(pets, base_url)

    def delete_variant(self, pet_id: str, tier: str, base_url: str) -> list[dict[str, Any]]:
        if not _SAFE_PET_ID_RE.fullmatch(pet_id):
            raise ValueError("无效的 pet_id")
        if tier not in _PET_TIER_LABELS:
            raise ValueError("无效的版本")
        with self._lock:
            pets = self._read_pets()
            pet = next((item for item in pets if item["pet_id"] == pet_id), None)
            if pet is not None:
                removed = pet["variants"].pop(tier, None)
                hide_legacy_hd = tier == "hd" and not pet.get("hide_legacy_hd")
                if hide_legacy_hd:
                    pet["hide_legacy_hd"] = True
                if removed is not None or hide_legacy_hd:
                    pet["updated_at"] = _now_iso()
                    self._write_pets(pets)
                    self._prune(pets)
            return self._catalog(pets, base_url)

    def delete_pet(self, pet_id: str, base_url: str) -> list[dict[str, Any]]:
        if not _SAFE_PET_ID_RE.fullmatch(pet_id):
            raise ValueError("无效的 pet_id")
        with self._lock:
            pets = [p for p in self._read_pets() if p["pet_id"] != pet_id]
            self._write_pets(pets)
            self._prune(pets)
            return self._catalog(pets, base_url)


_WALLPAPER_MIME_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
MAX_WALLPAPER_UPLOAD_BYTES = 64 * 1024 * 1024  # 64 MiB lossless 4K/8K image
MAX_WALLPAPER_CATALOG_BYTES = 512 * 1024
_MAX_PUBLIC_WALLPAPER_CATALOG_BYTES = 240 * 1024
_MAX_WALLPAPER_COUNT = 256
_LEGACY_WALLPAPER = {
    "id": "songyu_wallpaper_4k",
    "pet_id": "songyu",
    "form_id": None,
    "title": "宋玉 4K 原画壁纸",
    "filename": "songyu_wallpaper_4k.png",
    "mime_type": "image/png",
    "width": 3840,
    "height": 2160,
    "size_bytes": 9_100_329,
    "sha256": "590747789d5d20f60da63be80d7f185ff46905c61b36c2bdb2fc1d5905de0b76",
    "is_default": True,
}


def _png_wallpaper_dimensions(stream: BinaryIO, size: int) -> tuple[int, int] | None:
    if stream.read(8) != b"\x89PNG\r\n\x1a\n":
        return None
    dimensions = None
    has_pixels = False
    while stream.tell() + 12 <= size:
        length, name = struct.unpack(">I4s", stream.read(8))
        if stream.tell() + length + 4 > size:
            break
        checksum = zlib.crc32(name)
        if dimensions is None:
            if name != b"IHDR" or length != 13:
                break
            header = stream.read(13)
            dimensions = struct.unpack(">II", header[:8])
            checksum = zlib.crc32(header, checksum)
        else:
            remaining = length
            while remaining:
                data = stream.read(min(STREAM_CHUNK_BYTES, remaining))
                if not data:
                    return None
                checksum = zlib.crc32(data, checksum)
                remaining -= len(data)
        if checksum != int.from_bytes(stream.read(4), "big"):
            break
        if name == b"IDAT" and length > 0:
            has_pixels = True
        if name == b"IEND":
            return dimensions if not length and has_pixels and stream.tell() == size else None
    return None


def _wallpaper_dimensions(stream: BinaryIO, suffix: str, size: int) -> tuple[int, int]:
    if suffix == ".png":
        dimensions = _png_wallpaper_dimensions(stream, size)
        if dimensions is not None:
            return dimensions
    elif suffix in {".jpg", ".jpeg"} and stream.read(2) == b"\xff\xd8":
        stream.seek(size - 2)
        if stream.read(2) == b"\xff\xd9":
            stream.seek(2)
            dimensions = None
            while stream.tell() + 4 <= size:
                if stream.read(1) != b"\xff":
                    break
                marker = stream.read(1)
                while marker == b"\xff":
                    marker = stream.read(1)
                length = int.from_bytes(stream.read(2), "big")
                end = stream.tell() + length - 2
                if length < 2 or end >= size - 2:
                    break
                if marker == b"\xda" and dimensions is not None:
                    return dimensions
                if marker and marker[0] in {0xC0, 0xC1, 0xC2} and length >= 8:
                    _, height, width = struct.unpack(">BHH", stream.read(5))
                    dimensions = width, height
                stream.seek(end)
    elif suffix == ".webp":
        header = stream.read(12)
        if header[:4] == b"RIFF" and header[8:] == b"WEBP" and int.from_bytes(header[4:8], "little") + 8 == size:
            while stream.tell() + 8 <= size:
                name, length = struct.unpack("<4sI", stream.read(8))
                end = stream.tell() + length + (length & 1)
                if end > size:
                    break
                data = stream.read(min(10, length))
                if name == b"VP8L" and len(data) >= 5 and data[0] == 0x2F:
                    bits = int.from_bytes(data[1:5], "little")
                    return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
                if name == b"VP8 " and len(data) == 10 and data[3:6] == b"\x9d\x01\x2a":
                    width, height = struct.unpack("<HH", data[6:10])
                    return width & 0x3FFF, height & 0x3FFF
                stream.seek(end)
    raise ValueError("壁纸文件格式无效或与文件扩展名不符")


if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [(field, ctypes.c_longlong) for field in
                    ("creation_time", "access_time", "write_time", "change_time")] + [("attributes", wintypes.DWORD)]

    _get_file_info = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
    _get_file_info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    _get_file_info.restype = wintypes.BOOL


def _wallpaper_file_version(stream: BinaryIO, info: os.stat_result) -> tuple[int, ...] | None:
    if os.name == "nt":
        basic = _FileBasicInfo()
        # Python 3.12 st_ctime on Windows is creation time. NT ChangeTime
        # also changes on same-size writes followed by restoring LastWriteTime.
        if not _get_file_info(msvcrt.get_osfhandle(stream.fileno()), 0, ctypes.byref(basic), ctypes.sizeof(basic)):
            return None
        changed = basic.change_time
    else:
        changed = info.st_ctime_ns
    if not changed or not info.st_ino:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed


@dataclass(frozen=True)
class _WallpaperProof:
    version: tuple[int, ...] | None
    digest: str
    dimensions: tuple[int, int] | None = None


@dataclass(frozen=True)
class _WallpaperSnapshot:
    listed: bytes
    proofs: MappingProxyType
    public: bytes


class WallpaperStore:
    """Serve legacy uploads and atomically publish immutable wallpaper revisions."""

    def __init__(self, wallpapers_dir: Path) -> None:
        self.wallpapers_dir = wallpapers_dir
        self.wallpapers_dir.mkdir(parents=True, exist_ok=True)
        self.catalog_path = wallpapers_dir / "catalog.json"
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._snapshot: _WallpaperSnapshot | None = None
        self._proof_jobs: dict[tuple, Future[_WallpaperProof | None]] = {}
        self._epoch = 0
        legacy = self._file_proof(_LEGACY_WALLPAPER)
        self._legacy_available = legacy is not None and legacy.digest == _LEGACY_WALLPAPER["sha256"]

    @staticmethod
    def _valid_name(filename: str) -> bool:
        return (
            ".." not in filename
            and _SAFE_FILENAME_RE.fullmatch(filename) is not None
            and not _WINDOWS_DEVICE_RE.match(filename)
            and Path(filename).suffix.lower() in _WALLPAPER_MIME_TYPES
        )

    def resolve_download(self, filename: str) -> Path | None:
        if not self._valid_name(filename):
            return None
        path = self.wallpapers_dir / filename
        return path if stat.S_ISREG(_path_mode(path)) else None

    def _file_proof(self, asset: dict[str, Any], previous: _WallpaperProof | None = None,
                    *, dimensions: bool = False) -> _WallpaperProof | None:
        filename = asset["filename"]
        try:
            path = self.resolve_download(filename)
            if path is None:
                return None
            with path.open("rb") as stream:
                info = os.fstat(stream.fileno())
                if info.st_size != asset["size_bytes"] or not os.path.samestat(info, path.lstat()):
                    return None
                version = _wallpaper_file_version(stream, info)
                if version is not None and previous is not None and previous.version == version:
                    return previous

                def still_current() -> bool:
                    return (version == _wallpaper_file_version(stream, os.fstat(stream.fileno()))
                            and os.path.samestat(info, path.lstat()))

                def verify() -> _WallpaperProof | None:
                    shape = _wallpaper_dimensions(stream, path.suffix.lower(), info.st_size) if dimensions else None
                    stream.seek(0)
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    return _WallpaperProof(version, digest, shape) if still_current() else None

                if version is None:
                    return verify()
                key = filename, version, dimensions
                with self._lock:
                    job = self._proof_jobs.get(key)
                    owner = job is None
                    if owner:
                        if len(self._proof_jobs) >= _MAX_WALLPAPER_COUNT:
                            oldest = next((k for k, v in self._proof_jobs.items() if v.done()), None)
                            if oldest is not None:
                                del self._proof_jobs[oldest]
                        job = self._proof_jobs[key] = Future()
                if not owner:
                    proof = job.result()
                    return proof if still_current() else None
                try:
                    proof = verify()
                except BaseException as error:
                    with self._lock:
                        del self._proof_jobs[key]
                    job.set_exception(error)
                    raise
                if proof is None:
                    with self._lock:
                        del self._proof_jobs[key]
                job.set_result(proof)
                return proof
        except OSError:
            return None

    def _read_catalog(self) -> dict[str, Any] | None:
        try:
            with self.catalog_path.open("rb") as stream:
                catalog = json.load(stream)
        except FileNotFoundError:
            return None
        if (not isinstance(catalog, dict) or type(catalog.get("schema_version")) is not int
                or catalog["schema_version"] != 1
                or not isinstance(catalog.get("revision"), str)
                or not isinstance(catalog.get("wallpapers"), list)
                or not isinstance(catalog.get("published_filenames"), dict)):
            raise ValueError("壁纸目录文件无效")
        return catalog

    @staticmethod
    def _public_catalog(assets: list[dict[str, Any]]) -> dict[str, Any]:
        body = json.dumps(assets, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return {"schema_version": 1, "revision": hashlib.sha256(body).hexdigest(), "wallpapers": assets}

    def get_catalog(self) -> dict[str, Any]:
        while True:
            with self._lock:
                epoch, previous = self._epoch, self._snapshot
            catalog = self._read_catalog()
            assets = ([_LEGACY_WALLPAPER] if catalog is None
                      else [self._asset_metadata(row) for row in catalog["wallpapers"]])
            listed = json.dumps(assets, sort_keys=True).encode("ascii")
            proofs = {}
            visible = []
            for asset in assets:
                identity = asset["filename"], asset["size_bytes"]
                if identity not in proofs:
                    old = previous.proofs.get(identity) if previous is not None else None
                    proofs[identity] = self._file_proof(asset, old)
                proof = proofs[identity]
                if proof is not None and proof.digest == asset["sha256"]:
                    visible.append(asset)
            snapshot = previous
            if snapshot is None or listed != snapshot.listed or proofs != snapshot.proofs:
                public = json.dumps(self._public_catalog(visible)).encode("ascii")
                snapshot = _WallpaperSnapshot(listed, MappingProxyType(proofs), public)
            with self._lock:
                if self._epoch != epoch or self._snapshot is not previous:
                    continue
                if catalog is None and visible:
                    self._legacy_available = True
                self._snapshot = snapshot
            return json.loads(snapshot.public)

    @classmethod
    def _asset_metadata(cls, row: object) -> dict[str, Any]:
        if not isinstance(row, dict):
            raise ValueError("壁纸条目必须是对象")
        asset_id, pet_id, form_id = (row.get(field) for field in ("id", "pet_id", "form_id"))
        if any(not isinstance(value, str) or not _SAFE_PET_ID_RE.fullmatch(value) for value in (asset_id, pet_id)):
            raise ValueError("无效的壁纸 id 或 pet_id")
        if "form_id" not in row or (
            form_id is not None and (not isinstance(form_id, str) or not _SAFE_PET_ID_RE.fullmatch(form_id))
        ):
            raise ValueError("无效的壁纸 form_id")
        title = row.get("title")
        if (not isinstance(title, str) or not title.strip() or len(title) > 160
                or any(ord(char) < 32 or 127 <= ord(char) <= 159 or 0xD800 <= ord(char) <= 0xDFFF for char in title)):
            raise ValueError("无效的壁纸标题")
        filename = row.get("filename")
        if not isinstance(filename, str) or not cls._valid_name(filename):
            raise ValueError("无效的壁纸文件名")
        mime_type = row.get("mime_type")
        if mime_type != _WALLPAPER_MIME_TYPES[Path(filename).suffix.lower()]:
            raise ValueError("壁纸 MIME 类型与文件名不符")
        width, height, size = (row.get(field) for field in ("width", "height", "size_bytes"))
        if (any(type(value) is not int or not 1 <= value <= 16_384 for value in (width, height))
                or width * height > 100_000_000):
            raise ValueError("无效的壁纸尺寸")
        if type(size) is not int or not 1 <= size <= MAX_WALLPAPER_UPLOAD_BYTES:
            raise ValueError("无效的壁纸文件大小")
        digest = row.get("sha256")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest.lower()):
            raise ValueError("无效的壁纸 SHA-256")
        is_default = row.get("is_default")
        if type(is_default) is not bool:
            raise ValueError("壁纸 is_default 必须是布尔值")
        return {
            "id": asset_id, "pet_id": pet_id, "form_id": form_id, "title": title.strip(),
            "filename": filename, "mime_type": mime_type, "width": width, "height": height,
            "size_bytes": size, "sha256": digest.lower(), "is_default": is_default,
        }

    def publish_catalog(self, payload: dict[str, Any]) -> dict[str, Any]:
        rows = payload.get("wallpapers")
        if not isinstance(rows, list) or len(rows) > _MAX_WALLPAPER_COUNT:
            raise ValueError("无效的壁纸目录条目数量")
        assets = [self._asset_metadata(row) for row in rows]
        seen_ids: set[str] = set()
        defaults: set[tuple[str, str | None]] = set()
        with self._write_lock:
            previous = self._read_catalog()
            published = dict(previous["published_filenames"]) if previous is not None else {}
            verified = {}
            for asset in assets:
                filename = asset["filename"]
                if asset["id"] in seen_ids:
                    raise ValueError("壁纸 id 重复")
                seen_ids.add(asset["id"])
                if asset["is_default"]:
                    binding = (asset["pet_id"], asset["form_id"])
                    if binding in defaults:
                        raise ValueError("同一灵伴和形态只能有一张默认壁纸")
                    defaults.add(binding)
                previous_file = published.get(filename.lower())
                identity = {"filename": filename, "sha256": asset["sha256"]}
                if previous_file is not None and identity != previous_file:
                    raise ValueError(f"已发布的壁纸文件不可更改：{filename}")
                if filename.lower() == _LEGACY_WALLPAPER["filename"] and (
                    filename != _LEGACY_WALLPAPER["filename"] or asset["sha256"] != _LEGACY_WALLPAPER["sha256"]
                ):
                    raise ValueError("旧版宋玉壁纸必须保留原始字节")
                key = filename, asset["size_bytes"]
                if key not in verified:
                    verified[key] = self._file_proof(asset, dimensions=True)
                proof = verified[key]
                if proof is None or proof.digest != asset["sha256"] or proof.dimensions != (asset["width"], asset["height"]):
                    raise ValueError(f"壁纸文件摘要或尺寸校验失败：{filename}")
                published[filename.lower()] = identity
            catalog = self._public_catalog(assets)
            # Leave room for clients to wrap the public response with its source URL.
            if len(json.dumps(catalog, ensure_ascii=False).encode("utf-8")) > _MAX_PUBLIC_WALLPAPER_CATALOG_BYTES:
                raise ValueError("壁纸目录超过大小限制")
            # Commit the immutable filename history together with the visible revision.
            ReleaseStore._atomic_write(
                self.catalog_path, json.dumps({**catalog, "published_filenames": published}, ensure_ascii=True).encode("utf-8"),
            )
            snapshot = _WallpaperSnapshot(json.dumps(assets, sort_keys=True).encode("ascii"),
                                          MappingProxyType(verified), json.dumps(catalog).encode("ascii"))
            with self._lock:
                self._epoch += 1
                self._snapshot = snapshot
            return catalog

    def save_upload_stream(self, filename: str, rfile: Any, length: int, limit: int) -> dict[str, Any]:
        if not self._valid_name(filename):
            raise ValueError("非法的壁纸文件名（仅支持 png/jpg/jpeg/webp）")
        if length <= 0:
            raise ValueError("上传文件不能为空")
        if length > limit:
            raise OverflowError("壁纸文件超过大小限制")
        hasher = hashlib.sha256()
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=self.wallpapers_dir, prefix=".wallpaper.", delete=False
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                remaining = length
                while remaining:
                    chunk = rfile.read(min(STREAM_CHUNK_BYTES, remaining))
                    if not chunk:
                        raise ValueError("上传数据不完整，连接提前中断")
                    tmp_file.write(chunk)
                    hasher.update(chunk)
                    remaining -= len(chunk)
            digest = hasher.hexdigest()
            with self._write_lock:
                catalog = self._read_catalog()
                pinned = catalog["published_filenames"].get(filename.lower()) if catalog is not None else None
                legacy_name = filename.lower() == _LEGACY_WALLPAPER["filename"]
                with self._lock:
                    legacy_available = self._legacy_available
                if legacy_name and legacy_available:
                    pinned = {"filename": _LEGACY_WALLPAPER["filename"], "sha256": _LEGACY_WALLPAPER["sha256"]}
                if pinned is not None and (filename != pinned["filename"] or digest != pinned["sha256"]):
                    raise ValueError("已发布的壁纸文件不可更改，请使用新文件名")
                tmp_path.replace(self.wallpapers_dir / filename)
                tmp_path = None
                with self._lock:
                    self._epoch += 1
                    if filename == _LEGACY_WALLPAPER["filename"] and digest == _LEGACY_WALLPAPER["sha256"]:
                        self._legacy_available = True
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
        return {"filename": filename, "sha256": digest, "size_bytes": length}


class AddonPackStore(_LegacyPackStore):
    """Manage optional per-pet modular addon packs (e.g. widescreen spells) under <data_dir>/addon_packs."""

    def __init__(self, addon_dir: Path) -> None:
        super().__init__(addon_dir, "/downloads/addon-packs/")
        self.addon_dir = self.directory

    def save_upload_stream(
        self, filename: str, rfile: Any, content_length: int, max_bytes: int,
    ) -> dict[str, Any]:
        return super().save_upload_stream(
            filename, rfile, content_length, min(max_bytes, _ADDON_ARCHIVE_BYTES), validate_archive=True,
        )

    def _archive_metadata(self, handle: BinaryIO, size_bytes: int) -> dict[str, int]:
        if size_bytes > _ADDON_ARCHIVE_BYTES:
            raise ValueError("扩展包超过压缩大小限制")
        try:
            trailer = zipfile._EndRecData(handle)
            if trailer is None:
                raise ValueError("无效的扩展包 ZIP 文件")
            if trailer[zipfile._ECD_ENTRIES_TOTAL] > _ADDON_ARCHIVE_MEMBERS or trailer[zipfile._ECD_SIZE] > 16 * _MIB:
                raise ValueError("扩展包超过文件数量或目录大小限制")
            with zipfile.ZipFile(handle) as archive:
                members = archive.infolist()
                expanded = sum(member.file_size for member in members)
        except zipfile.BadZipFile as error:
            raise ValueError("无效的扩展包 ZIP 文件") from error
        if (len(members) > _ADDON_ARCHIVE_MEMBERS or not 0 < expanded <= _ADDON_ARCHIVE_BYTES
                or any(member.file_size > _ADDON_MEMBER_BYTES for member in members)):
            raise ValueError("扩展包超过解压大小、文件数量或单个文件限制")
        return {"expanded_size_bytes": expanded, "archive_members": len(members)}

    def public_catalog(self, public_base_url: str, *, extended: bool) -> dict[str, Any]:
        max_bytes = _ADDON_ARCHIVE_BYTES if extended else _LEGACY_MODULAR_ARCHIVE_BYTES
        max_entries = _ADDON_ARCHIVE_MEMBERS if extended else 1024
        packs = []
        for pack in self.get_catalog(public_base_url):
            try:
                compressed = _metadata_int(pack, "size_bytes", 0)
                expanded = _metadata_int(pack, "expanded_size_bytes", 0)
                members = _metadata_int(pack, "archive_members", 0)
            except ValueError:
                continue
            if 0 <= compressed <= max_bytes and 0 <= expanded <= max_bytes and 0 <= members <= max_entries:
                packs.append(pack)
        payload = {"packs": packs}
        if extended:
            payload["addon_archive_version"] = 2
        return payload

    def upsert_pack(self, payload: dict[str, Any], public_base_url: str) -> list[dict[str, Any]]:
        pet_id = str(payload.get("pet_id", "") or "").strip()
        addon_id = str(payload.get("addon_id", "") or "").strip()
        if not _SAFE_PET_ID_RE.match(pet_id):
            raise ValueError("无效的 pet_id")
        if not _SAFE_PET_ID_RE.match(addon_id):
            raise ValueError("无效的 addon_id")
        display_name = str(payload.get("display_name", addon_id) or addon_id).strip()[:80]
        category = str(payload.get("category", "wide-spells") or "wide-spells").strip()[:40]
        version = str(payload.get("version", "1.0.0") or "1.0.0").strip()[:40]
        description = str(payload.get("description", "") or "").strip()[:500]
        action_count = max(0, min(1000, _metadata_int(payload, "action_count", 0)))
        resolution = str(payload.get("resolution", "") or "").strip()[:80]
        filename = str(payload.get("filename", "") or "").strip()
        if not self._valid_filename(filename):
            raise ValueError("扩展包文件名非法")
        sha256_hex = str(payload.get("sha256", "") or "").strip().lower()
        _metadata_int(payload, "size_bytes", 0)

        entry = {
            "pet_id": pet_id,
            "addon_id": addon_id,
            "display_name": display_name,
            "category": category,
            "version": version,
            "description": description,
            "action_count": action_count,
            "resolution": resolution,
            "filename": filename,
            "download_url": f"/downloads/addon-packs/{filename}",
            "sha256": sha256_hex,
            "updated_at": str(payload.get("updated_at") or _now_iso()),
        }
        with self._lock:
            packs = [
                p for p in self._read_raw_packs()
                if not (str(p.get("pet_id", "")) == pet_id and str(p.get("addon_id", "")) == addon_id)
            ]
            packs.append(entry)
            packs.sort(key=lambda item: (str(item.get("pet_id", "")), str(item.get("addon_id", ""))))
            self._publish_pack(entry, packs)
            self._prune(packs)
        return self.get_catalog(public_base_url)

    def delete_pack(self, pet_id: str, addon_id: str, public_base_url: str) -> list[dict[str, Any]]:
        with self._lock:
            packs = self._read_raw_packs()
            kept = [
                p for p in packs
                if not (str(p.get("pet_id", "")) == pet_id and str(p.get("addon_id", "")) == addon_id)
            ]
            self._write_raw_packs(kept)
            self._prune(kept)
        return self.get_catalog(public_base_url)


class MusicPackStore(_LegacyPackStore):
    """Manage optional standalone official music packs under <data_dir>/music_packs."""

    def __init__(self, music_dir: Path) -> None:
        super().__init__(music_dir, "/downloads/music-packs/")
        self.music_dir = self.directory

    def save_upload_stream(
        self, filename: str, rfile: Any, content_length: int, max_bytes: int,
    ) -> dict[str, Any]:
        return super().save_upload_stream(filename, rfile, content_length, min(max_bytes, _LEGACY_MODULAR_ARCHIVE_BYTES))

    def _archive_metadata(self, handle: BinaryIO, size_bytes: int) -> dict[str, int]:
        if size_bytes > _LEGACY_MODULAR_ARCHIVE_BYTES:
            raise ValueError("音乐包超过压缩大小限制")
        return {}

    def upsert_pack(self, payload: dict[str, Any], public_base_url: str) -> list[dict[str, Any]]:
        pack_id = str(payload.get("pack_id", "") or "").strip()
        if not _SAFE_PET_ID_RE.match(pack_id):
            raise ValueError("无效的 pack_id")
        display_name = str(payload.get("display_name", pack_id) or pack_id).strip()[:100]
        version = str(payload.get("version", "1.0.0") or "1.0.0").strip()[:40]
        description = str(payload.get("description", "") or "").strip()[:500]
        track_count = max(0, min(2000, _metadata_int(payload, "track_count", 0)))
        filename = str(payload.get("filename", "") or "").strip()
        if not self._valid_filename(filename):
            raise ValueError("音乐包文件名非法")
        sha256_hex = str(payload.get("sha256", "") or "").strip().lower()
        _metadata_int(payload, "size_bytes", 0)

        entry = {
            "pack_id": pack_id,
            "display_name": display_name,
            "version": version,
            "description": description,
            "track_count": track_count,
            "filename": filename,
            "download_url": f"/downloads/music-packs/{filename}",
            "sha256": sha256_hex,
            "updated_at": str(payload.get("updated_at") or _now_iso()),
        }
        with self._lock:
            packs = [p for p in self._read_raw_packs() if str(p.get("pack_id", "")) != pack_id]
            packs.append(entry)
            packs.sort(key=lambda item: str(item.get("pack_id", "")))
            self._publish_pack(entry, packs)
            self._prune(packs)
        return self.get_catalog(public_base_url)

    def delete_pack(self, pack_id: str, public_base_url: str) -> list[dict[str, Any]]:
        with self._lock:
            packs = self._read_raw_packs()
            kept = [p for p in packs if str(p.get("pack_id", "")) != pack_id]
            self._write_raw_packs(kept)
            self._prune(kept)
        return self.get_catalog(public_base_url)


class CompanionServerApp:
    """Application state shared across HTTP handler threads."""

    def __init__(self, config: ServerConfig) -> None:
        self.config = config
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        self.feedback = FeedbackStore(self.config.data_dir / "feedback.db")
        self.releases = ReleaseStore(
            self.config.data_dir / "releases", initial_version=self.config.initial_version
        )
        self.hd_packs = HdPackStore(self.config.data_dir / "hd_packs")
        self.pet_store = PetStore(self.config.data_dir / "pet_store", self.hd_packs)
        self.addon_packs = AddonPackStore(self.config.data_dir / "addon_packs")
        self.music_packs = MusicPackStore(self.config.data_dir / "music_packs")
        self.wallpapers = WallpaperStore(self.config.data_dir / "wallpapers")
        self.sessions = SessionManager(self.config.session_secret)
        self.feedback_limiter = SlidingWindowLimiter(
            self.config.rate_limit_max, self.config.rate_limit_window_sec
        )
        self.login_limiter = SlidingWindowLimiter(
            self.config.login_limit_max, self.config.login_limit_window_sec
        )


_LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>桌面灵伴 · 管理后台登录</title>
<style>
  :root { --bg: #0f1719; --card: #182326; --line: #2e3d41; --text: #edf3ef; --muted: #9eb0ad; --accent: #4fd1c5; --danger: #ff9c92; }
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: var(--bg); color: var(--text);
         font-family: "Microsoft YaHei UI", "PingFang SC", system-ui, sans-serif; padding: 20px; }
  .card { width: 100%; max-width: 380px; background: var(--card); border: 1px solid var(--line); border-radius: 14px; padding: 28px; }
  h1 { margin: 0 0 6px; font-size: 20px; }
  p { margin: 0 0 20px; color: var(--muted); font-size: 13px; }
  label { display: block; font-size: 13px; margin-bottom: 6px; color: var(--muted); }
  input[type=password] { width: 100%; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--line);
                         background: #111a1c; color: var(--text); font-size: 14px; outline: none; }
  input[type=password]:focus { border-color: var(--accent); }
  button { margin-top: 16px; width: 100%; padding: 10px; border: none; border-radius: 8px; background: var(--accent);
           color: #0b1918; font-weight: 700; font-size: 14px; cursor: pointer; }
  button:disabled { opacity: 0.6; cursor: not-allowed; }
  .error { margin-top: 12px; color: var(--danger); font-size: 13px; min-height: 18px; }
</style>
</head>
<body>
  <form class="card" id="loginForm">
    <h1>桌面灵伴 · 运营后台</h1>
    <p>输入管理员口令查看用户反馈与管理版本发布</p>
    <label for="password">管理员口令</label>
    <input id="password" name="password" type="password" autocomplete="current-password" required autofocus>
    <button type="submit" id="submitBtn">登录后台</button>
    <div class="error" id="errorBox"></div>
  </form>
<script>
const form = document.getElementById('loginForm');
const err = document.getElementById('errorBox');
const btn = document.getElementById('submitBtn');
form.addEventListener('submit', async (e) => {
  e.preventDefault();
  err.textContent = '';
  btn.disabled = true;
  try {
    const resp = await fetch('/admin/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: document.getElementById('password').value })
    });
    const data = await resp.json().catch(() => ({}));
    if (resp.ok && data.ok) {
      window.location.href = '/admin';
      return;
    }
    err.textContent = data.error || '登录失败，请检查口令';
  } catch (_) {
    err.textContent = '网络请求失败，请重试';
  } finally {
    btn.disabled = false;
  }
});
</script>
</body>
</html>
"""

_ADMIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>桌面灵伴 · 运营后台</title>
<style>
  :root {
    --bg: #10181a; --panel: #172225; --elev: #202e32; --line: #314247;
    --text: #eef4f0; --muted: #9eb0ad; --accent: #4fd1c5; --accent-ink: #0a1b1a;
    --warn: #efc582; --danger: #ff9c92; --ok: #7ee787;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font-family: "Microsoft YaHei UI", "PingFang SC", system-ui, sans-serif; font-size: 14px; }
  header { display: flex; align-items: center; justify-content: space-between; gap: 12px;
           padding: 14px 22px; background: var(--panel); border-bottom: 1px solid var(--line); position: sticky; top: 0; z-index: 5; }
  .brand { font-size: 17px; font-weight: 700; display: flex; align-items: center; gap: 10px; }
  .tabs { display: flex; gap: 8px; }
  .tab { background: transparent; color: var(--muted); border: 1px solid var(--line); border-radius: 8px;
         padding: 7px 14px; cursor: pointer; font-size: 13px; }
  .tab.active { background: var(--accent); color: var(--accent-ink); border-color: var(--accent); font-weight: 700; }
  .btn { background: var(--elev); color: var(--text); border: 1px solid var(--line); border-radius: 8px;
         padding: 7px 12px; cursor: pointer; font-size: 13px; }
  .btn.primary { background: var(--accent); color: var(--accent-ink); border-color: var(--accent); font-weight: 700; }
  .btn:disabled { opacity: 0.55; cursor: not-allowed; }
  main { max-width: 1120px; margin: 0 auto; padding: 20px; }
  .stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 16px; }
  .stat { background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 14px 16px; }
  .stat .k { color: var(--muted); font-size: 12px; }
  .stat .v { font-size: 24px; font-weight: 700; margin-top: 4px; }
  .toolbar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; align-items: center; }
  select, input[type=text], textarea { background: var(--panel); color: var(--text); border: 1px solid var(--line);
                                       border-radius: 8px; padding: 8px 10px; font-size: 13px; font-family: inherit; }
  input[type=text] { min-width: 220px; }
  .list { display: flex; flex-direction: column; gap: 12px; }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 12px; padding: 16px; }
  .meta { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; font-size: 12px; color: var(--muted); }
  .tag { padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; background: var(--elev); color: var(--accent); }
  .tag.st-new { color: var(--warn); }
  .tag.st-resolved { color: var(--ok); }
  .tag.st-ignored { color: var(--muted); }
  .content { white-space: pre-wrap; word-break: break-word; line-height: 1.6; margin-bottom: 12px; }
  .extra { background: #10181a; border: 1px solid var(--line); border-radius: 8px; padding: 10px; margin-bottom: 12px;
           font-family: Consolas, monospace; font-size: 12px; white-space: pre-wrap; word-break: break-all; max-height: 220px; overflow: auto; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .actions input[type=text] { flex: 1; min-width: 200px; }
  .panel { background: var(--panel); border: 1px solid var(--line); border-radius: 12px; padding: 18px; margin-bottom: 16px; }
  .panel h2 { margin: 0 0 12px; font-size: 16px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 12px; }
  .field { display: flex; flex-direction: column; gap: 6px; margin-bottom: 12px; }
  .field label { color: var(--muted); font-size: 12px; }
  .hidden { display: none !important; }
  .msg { font-size: 13px; color: var(--accent); margin-left: 8px; }
  .empty { text-align: center; padding: 40px 12px; color: var(--muted); }
  .kv { font-family: Consolas, monospace; font-size: 12px; word-break: break-all; color: var(--muted); }
</style>
</head>
<body>
<header>
  <div class="brand">桌面灵伴 · 运营后台</div>
  <div class="tabs">
    <button class="tab active" id="tabFeedback" type="button">用户反馈</button>
    <button class="tab" id="tabRelease" type="button">版本发布</button>
    <button class="tab" id="tabPetStore" type="button">灵伴商店</button>
  </div>
  <button class="btn" id="logoutBtn" type="button">退出登录</button>
</header>
<main>
  <section id="viewFeedback">
    <div class="stats" id="statsBar"></div>
    <div class="toolbar">
      <select id="filterStatus">
        <option value="">全部状态</option>
        <option value="new">待处理</option>
        <option value="in_progress">处理中</option>
        <option value="resolved">已解决</option>
        <option value="ignored">已忽略</option>
      </select>
      <select id="filterCategory">
        <option value="">全部分类</option>
        <option value="bug">Bug 反馈</option>
        <option value="feature">功能建议</option>
        <option value="pet_wish">宠物许愿</option>
        <option value="other">其他反馈</option>
      </select>
      <input type="text" id="filterQuery" placeholder="搜索内容、联系方式、版本或备注...">
      <button class="btn primary" id="refreshBtn" type="button">刷新</button>
      <a class="btn" href="/admin/api/feedback.csv" style="text-decoration:none">导出 CSV</a>
    </div>
    <div class="list" id="feedbackList"></div>
  </section>

  <section id="viewRelease" class="hidden">
    <div class="panel">
      <h2>当前线上版本清单 (latest.json)</h2>
      <div id="currentReleaseInfo" class="kv">加载中...</div>
    </div>
    <div class="panel">
      <h2>上传安装包并发布新版本</h2>
      <div class="grid">
        <div class="field">
          <label for="relVersion">版本号（例如 3.0.1）</label>
          <input type="text" id="relVersion" placeholder="3.0.1">
        </div>
        <div class="field">
          <label for="relMinVersion">最低兼容版本</label>
          <input type="text" id="relMinVersion" value="3.0.0">
        </div>
      </div>
      <div class="field">
        <label for="relFile">选择安装包文件（.exe，可选；上传后自动计算 SHA-256）</label>
        <input type="file" id="relFile">
      </div>
      <div class="grid">
        <div class="field">
          <label for="relFilename">文件名（服务端 releases 目录内）</label>
          <input type="text" id="relFilename" placeholder="DesktopCompanion-Setup-3.0.1.exe">
        </div>
        <div class="field">
          <label for="relSha256">SHA-256（上传后自动填入）</label>
          <input type="text" id="relSha256" placeholder="自动计算或手工填写">
        </div>
      </div>
      <div class="field">
        <label for="relNotes">更新日志（支持多行）</label>
        <textarea id="relNotes" rows="5" placeholder="- 新增功能说明&#10;- 问题修复说明"></textarea>
      </div>
      <div class="actions">
        <label style="display:flex;align-items:center;gap:6px;cursor:pointer;">
          <input type="checkbox" id="relMandatory"> 标记为重要更新
        </label>
        <button class="btn" id="uploadOnlyBtn" type="button">1. 上传安装包</button>
        <button class="btn primary" id="publishBtn" type="button">2. 保存并发布版本清单</button>
        <span class="msg" id="releaseMsg"></span>
      </div>
    </div>
  </section>
  <section id="viewPetStore" class="hidden">
    <div class="toolbar">
      <button class="btn primary" id="refreshPetStoreBtn" type="button">刷新</button>
      <span class="msg" id="petStoreMsg" role="status"></span>
    </div>
    <div class="list" id="petStoreList"></div>
  </section>
</main>
<script>
const CATEGORY_LABEL = { bug: 'Bug 反馈', feature: '功能建议', pet_wish: '宠物许愿', other: '其他反馈' };
const STATUS_LABEL = { new: '待处理', in_progress: '处理中', resolved: '已解决', ignored: '已忽略' };

function el(tag, attrs, text) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (k === 'className') node.className = v;
      else node.setAttribute(k, v);
    }
  }
  if (text !== undefined) node.textContent = text;
  return node;
}

const views = { Feedback: loadFeedback, Release: loadRelease, PetStore: loadPetStore };
for (const key of Object.keys(views)) {
  document.getElementById('tab' + key).onclick = () => switchTab(key);
}
document.getElementById('logoutBtn').onclick = async () => {
  await fetch('/admin/logout', { method: 'POST' });
  window.location.href = '/admin';
};

function switchTab(which) {
  for (const key of Object.keys(views)) {
    document.getElementById('tab' + key).classList.toggle('active', key === which);
    document.getElementById('view' + key).classList.toggle('hidden', key !== which);
  }
  views[which]();
}

async function loadFeedback() {
  const params = new URLSearchParams();
  const st = document.getElementById('filterStatus').value;
  const cat = document.getElementById('filterCategory').value;
  const q = document.getElementById('filterQuery').value.trim();
  if (st) params.set('status', st);
  if (cat) params.set('category', cat);
  if (q) params.set('q', q);
  const resp = await fetch('/admin/api/feedback?' + params.toString());
  if (resp.status === 401) { window.location.href = '/admin'; return; }
  const data = await resp.json();
  renderStats(data.counts || {});
  renderFeedbackList(data.items || []);
}

function renderStats(counts) {
  const bar = document.getElementById('statsBar');
  bar.replaceChildren();
  const specs = [['全部反馈', counts.all || 0], ['待处理', counts.new || 0], ['处理中', counts.in_progress || 0], ['已解决', counts.resolved || 0]];
  for (const [k, v] of specs) {
    const box = el('div', { className: 'stat' });
    box.appendChild(el('div', { className: 'k' }, k));
    box.appendChild(el('div', { className: 'v' }, String(v)));
    bar.appendChild(box);
  }
}

function renderFeedbackList(items) {
  const list = document.getElementById('feedbackList');
  list.replaceChildren();
  if (!items.length) {
    list.appendChild(el('div', { className: 'empty' }, '暂无符合条件的反馈记录'));
    return;
  }
  for (const item of items) {
    const card = el('div', { className: 'card' });
    const meta = el('div', { className: 'meta' });
    meta.appendChild(el('strong', null, '#' + item.id));
    meta.appendChild(el('span', { className: 'tag' }, CATEGORY_LABEL[item.category] || item.category));
    meta.appendChild(el('span', { className: 'tag st-' + item.status }, STATUS_LABEL[item.status] || item.status));
    meta.appendChild(el('span', null, item.created_at));
    if (item.app_version) meta.appendChild(el('span', null, '版本 ' + item.app_version));
    if (item.pet_id) meta.appendChild(el('span', null, '灵伴 ' + item.pet_id));
    if (item.os_info) meta.appendChild(el('span', null, item.os_info));
    if (item.contact) meta.appendChild(el('span', null, '联系: ' + item.contact));
    if (item.client_ip) meta.appendChild(el('span', null, 'IP: ' + item.client_ip));
    card.appendChild(meta);

    card.appendChild(el('div', { className: 'content' }, item.content));

    if (item.extra_info) {
      const details = el('details');
      details.appendChild(el('summary', { style: 'cursor:pointer;color:var(--muted);margin-bottom:8px;font-size:12px;' }, '展开附带的环境与运行日志'));
      details.appendChild(el('pre', { className: 'extra' }, item.extra_info));
      card.appendChild(details);
    }

    const actions = el('div', { className: 'actions' });
    const sel = el('select');
    for (const [k, label] of Object.entries(STATUS_LABEL)) {
      const opt = el('option', { value: k }, label);
      if (k === item.status) opt.selected = true;
      sel.appendChild(opt);
    }
    const note = el('input', { type: 'text', placeholder: '添加处理备注...' });
    note.value = item.admin_note || '';
    const saveBtn = el('button', { className: 'btn primary', type: 'button' }, '保存状态');
    const msg = el('span', { className: 'msg' }, '');
    saveBtn.onclick = async () => {
      saveBtn.disabled = true;
      msg.textContent = '保存中...';
      try {
        const r = await fetch('/admin/api/feedback/' + item.id, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ status: sel.value, admin_note: note.value })
        });
        if (r.ok) {
          msg.textContent = '已保存';
          await loadFeedback();
        } else {
          msg.textContent = '保存失败';
        }
      } finally {
        saveBtn.disabled = false;
      }
    };
    actions.append(sel, note, saveBtn, msg);
    card.appendChild(actions);
    list.appendChild(card);
  }
}

async function loadRelease() {
  const resp = await fetch('/admin/api/release');
  if (resp.status === 401) { window.location.href = '/admin'; return; }
  const data = await resp.json();
  const m = data.manifest || {};
  document.getElementById('currentReleaseInfo').textContent = JSON.stringify(m, null, 2);
  document.getElementById('relVersion').value = m.version || '';
  document.getElementById('relMinVersion').value = m.min_supported_version || '3.0.0';
  document.getElementById('relFilename').value = m.filename || '';
  document.getElementById('relSha256').value = m.sha256 || '';
  document.getElementById('relNotes').value = m.notes || '';
  document.getElementById('relMandatory').checked = Boolean(m.mandatory);
}

function renderPetStore(pets) {
  const list = document.getElementById('petStoreList');
  list.replaceChildren();
  if (!pets.length) {
    list.appendChild(el('p', { className: 'empty' }, '暂无已上架灵伴'));
    return;
  }
  for (const pet of pets) {
    const card = el('div', { className: 'card' });
    const meta = el('div', { className: 'meta' });
    meta.append(el('strong', null, pet.display_name), el('span', null, pet.pet_id));
    card.appendChild(meta);
    if (pet.description) card.appendChild(el('div', { className: 'content' }, pet.description));
    for (const variant of Object.values(pet.variants)) {
      const row = el('div', { className: 'meta' });
      const size = (variant.size_bytes / 1048576).toFixed(2) + ' MiB';
      row.append(
        el('span', { className: 'tag' }, variant.label),
        el('span', null, variant.version + ' · ' + size)
      );
      card.appendChild(row);
    }
    const remove = el('button', { className: 'btn', type: 'button' }, '下架');
    remove.onclick = async () => {
      if (!window.confirm('确认下架「' + pet.display_name + '」？')) return;
      remove.disabled = true;
      const msg = document.getElementById('petStoreMsg');
      msg.textContent = '';
      try {
        const resp = await fetch('/admin/api/pet-store/' + encodeURIComponent(pet.pet_id), { method: 'DELETE' });
        if (resp.status === 401) { window.location.href = '/admin'; return; }
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.error || '下架失败');
        renderPetStore(data.pets);
        msg.textContent = '已下架「' + pet.display_name + '」';
      } catch (error) {
        msg.textContent = error.message;
        remove.disabled = false;
      }
    };
    card.appendChild(remove);
    list.appendChild(card);
  }
}

async function loadPetStore() {
  const msg = document.getElementById('petStoreMsg');
  msg.textContent = '加载中…';
  try {
    const resp = await fetch('/admin/api/pet-store');
    if (resp.status === 401) { window.location.href = '/admin'; return; }
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || '灵伴列表加载失败');
    renderPetStore(data.pets);
    msg.textContent = '';
  } catch (error) {
    msg.textContent = error.message;
  }
}

document.getElementById('uploadOnlyBtn').onclick = async () => {
  const fileInput = document.getElementById('relFile');
  const msg = document.getElementById('releaseMsg');
  const file = fileInput.files && fileInput.files[0];
  if (!file) { msg.textContent = '请先选择安装包文件'; return; }
  const targetName = (document.getElementById('relFilename').value.trim() || file.name).replace(/[^A-Za-z0-9._-]/g, '_');
  msg.textContent = '正在上传 ' + targetName + '...';
  const resp = await fetch('/admin/api/release/upload/' + encodeURIComponent(targetName), {
    method: 'PUT',
    headers: { 'Content-Type': 'application/octet-stream' },
    body: file
  });
  const data = await resp.json().catch(() => ({}));
  if (resp.ok && data.ok) {
    document.getElementById('relFilename').value = data.filename;
    document.getElementById('relSha256').value = data.sha256;
    msg.textContent = '上传完成 (' + (data.size_bytes / 1048576).toFixed(2) + ' MB)，请点击“保存并发布版本清单”';
  } else {
    msg.textContent = data.error || '上传失败';
  }
};

document.getElementById('publishBtn').onclick = async () => {
  const msg = document.getElementById('releaseMsg');
  msg.textContent = '发布中...';
  const resp = await fetch('/admin/api/release/metadata', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      version: document.getElementById('relVersion').value.trim(),
      min_supported_version: document.getElementById('relMinVersion').value.trim(),
      filename: document.getElementById('relFilename').value.trim(),
      sha256: document.getElementById('relSha256').value.trim(),
      notes: document.getElementById('relNotes').value,
      mandatory: document.getElementById('relMandatory').checked
    })
  });
  const data = await resp.json().catch(() => ({}));
  if (resp.ok && data.ok) {
    msg.textContent = '版本清单已更新！';
    await loadRelease();
  } else {
    msg.textContent = data.error || '发布失败';
  }
};

document.getElementById('refreshBtn').onclick = loadFeedback;
document.getElementById('refreshPetStoreBtn').onclick = loadPetStore;
document.getElementById('filterStatus').onchange = loadFeedback;
document.getElementById('filterCategory').onchange = loadFeedback;
document.getElementById('filterQuery').addEventListener('keydown', (e) => { if (e.key === 'Enter') loadFeedback(); });
loadFeedback();
</script>
</body>
</html>
"""


class CompanionHTTPServer(HTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], app: CompanionServerApp) -> None:
        self.app = app
        super().__init__(server_address, CompanionRequestHandler)
        self._workers = ThreadPoolExecutor(max_workers=HTTP_WORKERS, thread_name_prefix="companion-http")
        self._request_slots = threading.BoundedSemaphore(HTTP_WORKERS + HTTP_PENDING_REQUESTS)

    def process_request(self, request: Any, client_address: tuple[str, int]) -> None:
        if not self._request_slots.acquire(blocking=False):
            try:
                request.setblocking(False)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n"
                    b"Retry-After: 1\r\nConnection: close\r\n\r\n"
                )
            except OSError:
                _LOGGER.debug("Could not send overload response to %s", client_address)
            finally:
                self.shutdown_request(request)
            return
        try:
            self._workers.submit(self._process_request, request, client_address)
        except RuntimeError:
            self._request_slots.release()
            self.shutdown_request(request)

    def _process_request(self, request: Any, client_address: tuple[str, int]) -> None:
        try:
            self.finish_request(request, client_address)
        except _CLIENT_DISCONNECTS:
            _LOGGER.debug("Client disconnected: %s", client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            try:
                self.shutdown_request(request)
            finally:
                self._request_slots.release()

    def server_close(self) -> None:
        super().server_close()
        # TCPServer also calls server_close() when binding fails.
        if hasattr(self, "_workers"):
            self._workers.shutdown()


class CompanionRequestHandler(BaseHTTPRequestHandler):
    timeout = 30
    protocol_version = "HTTP/1.1"
    server: CompanionHTTPServer

    def log_message(self, format: str, *args: object) -> None:
        _LOGGER.info("%s - " + format, self._client_ip(), *args)

    def handle(self) -> None:
        try:
            super().handle()
        except _CLIENT_DISCONNECTS:
            _LOGGER.debug("Client disconnected: %s", self.client_address)

    def _client_ip(self) -> str:
        peer = self.client_address[0]
        trusted = self.server.app.config.trusted_proxies
        forwarded = getattr(self, "headers", {}).get("X-Forwarded-For", "")
        if forwarded and peer in trusted:
            for hop in reversed(forwarded.split(",")):
                if "%" in hop:
                    break
                try:
                    address = str(ip_address(hop.strip()))
                except ValueError:
                    break
                if address not in trusted:
                    return address
        return peer

    def _public_base_url(self) -> str:
        if self.server.app.config.public_base_url:
            return self.server.app.config.public_base_url
        proto = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip() or "http"
        if proto != "https" or self.client_address[0] not in self.server.app.config.trusted_proxies:
            proto = "http"
        host = self.headers.get("Host", "").strip(" \t")
        if not _valid_public_host(host):
            host = f"127.0.0.1:{self.server.server_port}"
        return f"{proto}://{host}"

    def _admin_origin_allowed(self) -> bool:
        if not urlparse(self.path).path.startswith("/admin/"):
            return True
        origin = self.headers.get("Origin")
        site = self.headers.get("Sec-Fetch-Site")
        if ((origin is None or origin == self._public_base_url().rstrip("/"))
                and site in {None, "none", "same-origin"}):
            return True
        self.close_connection = True
        self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Invalid request origin"})
        return False

    def _secure_cookie_attribute(self) -> str:
        return "; Secure" if self._public_base_url().startswith("https://") else ""

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(
        self, status: int, payload: dict[str, Any], extra_headers: dict[str, str] | None = None
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers)

    def _send_html(self, status: int, html_text: str) -> None:
        self._send_bytes(
            status,
            html_text.encode("utf-8"),
            "text/html; charset=utf-8",
            {"Cache-Control": "no-store"},
        )

    def _read_json_body(self, max_bytes: int) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length", "0").strip()
        if not (raw_len.isascii() and raw_len.isdecimal() and len(raw_len) <= 20):
            self._send_json(HTTPStatus.LENGTH_REQUIRED, {"ok": False, "error": "缺少有效的 Content-Length"})
            return None
        length = int(raw_len)
        if length > max_bytes:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "请求内容过大"})
            return None
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "无效的 JSON 请求体"})
            return None
        if not isinstance(data, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "JSON 顶层必须是对象"})
            return None
        return data

    def _is_authenticated(self) -> bool:
        cookie_header = self.headers.get("Cookie", "")
        if not cookie_header:
            return False
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_header)
        except Exception:
            return False
        morsel = cookie.get(SESSION_COOKIE_NAME)
        if morsel is None:
            return False
        return self.server.app.sessions.verify(morsel.value)

    def _require_admin(self) -> bool:
        if not self._is_authenticated():
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "未登录或登录已过期"})
            return False
        return True

    def do_HEAD(self) -> None:
        self.do_GET()

    def _serve_pack_catalog(self, kind: str) -> None:
        app = self.server.app
        extended = kind == "addon-packs" and self.headers.get(_ADDON_ARCHIVE_HEADER) == "2"
        headers = {"Cache-Control": "no-cache"}
        if kind == "addon-packs":
            headers["Vary"] = _ADDON_ARCHIVE_HEADER

        signed_dir = app.config.signed_pack_catalog_dir
        if signed_dir is not None:
            name = f"{kind}-v2.json" if extended else f"{kind}.json"
            path = signed_dir / name
            limit = _MIB // 2 if kind == "hd-packs" else 2 * _MIB
            try:
                if not stat.S_ISREG(_path_mode(path)):
                    raise ValueError("Signed pack catalog is missing")
                with path.open("rb") as handle:
                    body = handle.read(limit + 1)
                if len(body) > limit:
                    raise ValueError("Signed pack catalog is too large")
                envelope = json.loads(body.decode("utf-8"))
                if (not isinstance(envelope, dict) or envelope.get("catalog_type") != kind
                        or not isinstance(envelope.get("signature"), str)
                        or (kind == "addon-packs" and (envelope.get("addon_archive_version") == 2) != extended)):
                    raise ValueError("Signed pack catalog does not match its endpoint")
            except (OSError, ValueError, RecursionError):
                _LOGGER.exception("Cannot serve signed pack catalog %s", name)
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "资源包目录暂不可用"}, headers)
            else:
                self._send_bytes(HTTPStatus.OK, body, "application/json; charset=utf-8", headers)
            return

        base = self._public_base_url()
        if kind == "addon-packs":
            payload = app.addon_packs.public_catalog(base, extended=extended)
        elif kind == "pet-store":
            payload = {"pets": app.pet_store.get_catalog(base)}
        else:
            store = app.hd_packs if kind == "hd-packs" else app.music_packs
            payload = {"packs": store.get_catalog(base)}
        self._send_json(HTTPStatus.OK, payload, headers)

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path

        if path in {"/", "/health"}:
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "service": "desktop-companion-server"},
            )
            return

        if path == "/api/v1/update/latest":
            manifest = self.server.app.releases.get_manifest(self._public_base_url())
            self._send_json(HTTPStatus.OK, manifest, {"Cache-Control": "no-cache"})
            return

        if path == "/api/v1/update/files":
            files = self.server.app.releases.current_files_bytes()
            if files is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "增量文件清单不可用"})
            else:
                self._send_bytes(
                    HTTPStatus.OK, files,
                    "application/json; charset=utf-8", {"Cache-Control": "no-cache"},
                )
            return

        if path == "/api/v1/hd-packs":
            self._serve_pack_catalog("hd-packs")
            return

        if path == "/api/v1/pet-store":
            self._serve_pack_catalog("pet-store")
            return

        if path == "/api/v1/wallpapers":
            try:
                catalog = self.server.app.wallpapers.get_catalog()
            except (OSError, ValueError):
                _LOGGER.exception("Could not read wallpaper catalog")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "壁纸目录不可用"})
                return
            self._send_json(HTTPStatus.OK, catalog, {"Cache-Control": "no-cache"})
            return

        if path == "/api/v1/addon-packs":
            self._serve_pack_catalog("addon-packs")
            return

        if path == "/api/v1/music-packs":
            self._serve_pack_catalog("music-packs")
            return

        if path.startswith("/downloads/pet-store/previews/"):
            filename = unquote(path.removeprefix("/downloads/pet-store/previews/"))
            body = self.server.app.pet_store.read_preview(filename)
            if body is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "灵伴预览图不存在"})
            else:
                self._send_bytes(
                    HTTPStatus.OK, body, _PET_PREVIEW_TYPES[Path(filename).suffix.lower()],
                    {"Cache-Control": "public, max-age=86400"},
                )
            return

        if path.startswith("/downloads/pet-store/"):
            filename = unquote(path.removeprefix("/downloads/pet-store/"))
            handle = self.server.app.pet_store.open_download(filename)
            if handle is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "灵伴资源包不存在"})
            else:
                with handle:
                    self._serve_file(handle, filename)
            return

        if path.startswith("/downloads/wallpapers/"):
            filename = unquote(path.removeprefix("/downloads/wallpapers/"))
            self._serve_file_path(self.server.app.wallpapers.resolve_download(filename), "原画壁纸不存在")
            return

        if path.startswith("/downloads/hd-packs/"):
            filename = unquote(path[len("/downloads/hd-packs/"):])
            self._serve_open_file(self.server.app.hd_packs.open_download(filename), filename, "高清资源包不存在")
            return

        if path.startswith("/downloads/addon-packs/"):
            filename = unquote(path.removeprefix("/downloads/addon-packs/"))
            self._serve_open_file(self.server.app.addon_packs.open_download(filename), filename, "扩展资源包不存在")
            return

        if path.startswith("/downloads/music-packs/"):
            filename = unquote(path.removeprefix("/downloads/music-packs/"))
            self._serve_open_file(self.server.app.music_packs.open_download(filename), filename, "音乐资源包不存在")
            return

        for prefix in ("/api/v1/update/objects/", "/downloads/objects/"):
            if not path.startswith(prefix):
                continue
            digest = path.removeprefix(prefix)
            handle = self.server.app.releases.open_object(digest) if _SHA256_RE.fullmatch(digest) else None
            self._serve_open_file(handle, digest, "发布对象不存在", {
                "Cache-Control": "public, max-age=31536000, immutable",
                "ETag": f'"{digest}"',
            })
            return

        if path.startswith("/downloads/"):
            filename = unquote(path[len("/downloads/"):])
            self._serve_download(filename)
            return

        if path in {"/admin", "/admin/"}:
            self._send_html(HTTPStatus.OK, _ADMIN_HTML if self._is_authenticated() else _LOGIN_HTML)
            return

        if path == "/admin/api/feedback":
            if not self._require_admin():
                return
            qs = parse_qs(parsed.query)
            status = (qs.get("status") or [""])[0].strip()
            category = (qs.get("category") or [""])[0].strip()
            query = (qs.get("q") or [""])[0].strip()[:100]
            try:
                limit = min(200, max(1, int((qs.get("limit") or ["50"])[0])))
                offset = max(0, int((qs.get("offset") or ["0"])[0]))
            except ValueError:
                limit, offset = 50, 0
            result = self.server.app.feedback.list_items(
                status=status, category=category, query=query, limit=limit, offset=offset
            )
            self._send_json(HTTPStatus.OK, {"ok": True, **result})
            return

        if path == "/admin/api/feedback.csv":
            if not self._require_admin():
                return
            csv_bytes = self.server.app.feedback.export_csv()
            self._send_bytes(
                HTTPStatus.OK,
                csv_bytes,
                "text/csv; charset=utf-8",
                {"Content-Disposition": 'attachment; filename="desktop-companion-feedback.csv"'},
            )
            return

        if path == "/admin/api/release":
            if not self._require_admin():
                return
            manifest = self.server.app.releases.get_manifest(self._public_base_url())
            files = self.server.app.releases.list_files()
            self._send_json(HTTPStatus.OK, {"ok": True, "manifest": manifest, "files": files})
            return

        if path == "/admin/api/hd-packs":
            if not self._require_admin():
                return
            packs = self.server.app.hd_packs.get_catalog(self._public_base_url())
            files = self.server.app.hd_packs.list_files()
            self._send_json(HTTPStatus.OK, {"ok": True, "packs": packs, "files": files})
            return

        if path == "/admin/api/pet-store":
            if not self._require_admin():
                return
            catalog = self.server.app.pet_store.get_admin_catalog(self._public_base_url())
            self._send_json(HTTPStatus.OK, {"ok": True, **catalog}, {"Cache-Control": "no-store"})
            return

        if path == "/admin/api/addon-packs":
            if not self._require_admin():
                return
            packs = self.server.app.addon_packs.get_catalog(self._public_base_url())
            files = self.server.app.addon_packs.list_files()
            self._send_json(HTTPStatus.OK, {"ok": True, "packs": packs, "files": files})
            return

        if path == "/admin/api/music-packs":
            if not self._require_admin():
                return
            packs = self.server.app.music_packs.get_catalog(self._public_base_url())
            files = self.server.app.music_packs.list_files()
            self._send_json(HTTPStatus.OK, {"ok": True, "packs": packs, "files": files})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})

    def do_POST(self) -> None:
        if not self._admin_origin_allowed():
            return
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/v1/feedback":
            self._handle_feedback_submit()
            return

        if path == "/api/v1/update/delta":
            # This endpoint deliberately does not consume a request body.
            self.close_connection = True
            self._send_json(HTTPStatus.GONE, {
                "error": "legacy_delta_retired",
                "message": "Dynamic delta ZIP endpoint is retired; download the full installer or use /api/v1/update/objects/<sha256>.",
            }, {"Connection": "close"})
            return

        if path in {"/admin/api/release/objects/check", "/admin/api/release/files"}:
            self._handle_release_files(path)
            return

        if path == "/admin/login":
            self._handle_admin_login()
            return

        if path == "/admin/logout":
            self._send_json(
                HTTPStatus.OK,
                {"ok": True},
                {
                    "Set-Cookie": f"{SESSION_COOKIE_NAME}=; HttpOnly; SameSite=Lax; Path=/admin; Max-Age=0{self._secure_cookie_attribute()}"
                },
            )
            return

        if path == "/admin/api/release/metadata":
            if not self._require_admin():
                return
            data = self._read_json_body(MAX_METADATA_BODY_BYTES)
            if data is None:
                return
            try:
                manifest = self.server.app.releases.save_metadata(data, self._public_base_url())
            except ValueError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
                return
            except OSError:
                _LOGGER.exception("Could not publish release")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "发布失败"})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "manifest": manifest})
            return

        if path == "/admin/api/hd-packs/upsert":
            if not self._require_admin():
                return
            data = self._read_json_body(MAX_METADATA_BODY_BYTES)
            if data is None:
                return
            try:
                packs = self.server.app.hd_packs.upsert_pack(data, self._public_base_url())
            except ValueError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
                return
            except OSError:
                _LOGGER.exception("Could not publish HD pack")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "高清资源包发布失败"})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "packs": packs})
            return

        if path == "/admin/api/addon-packs/upsert":
            if not self._require_admin():
                return
            data = self._read_json_body(MAX_METADATA_BODY_BYTES)
            if data is None:
                return
            try:
                packs = self.server.app.addon_packs.upsert_pack(data, self._public_base_url())
            except ValueError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
                return
            except OSError:
                _LOGGER.exception("Could not publish addon pack")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "扩展资源包发布失败"})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "packs": packs})
            return

        if path == "/admin/api/music-packs/upsert":
            if not self._require_admin():
                return
            data = self._read_json_body(MAX_METADATA_BODY_BYTES)
            if data is None:
                return
            try:
                packs = self.server.app.music_packs.upsert_pack(data, self._public_base_url())
            except ValueError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
                return
            except OSError:
                _LOGGER.exception("Could not publish music pack")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "音乐资源包发布失败"})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "packs": packs})
            return

        if path == "/admin/api/pet-store/upsert":
            if not self._require_admin():
                return
            data = self._read_json_body(MAX_METADATA_BODY_BYTES)
            if data is None:
                return
            try:
                pets = self.server.app.pet_store.upsert_pet(data, self._public_base_url())
            except ValueError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
                return
            except OSError:
                _LOGGER.exception("Could not update pet store")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "灵伴商店更新失败"})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "pets": pets})
            return

        if path == "/admin/api/wallpapers/catalog":
            if not self._require_admin():
                return
            data = self._read_json_body(MAX_WALLPAPER_CATALOG_BYTES)
            if data is None:
                return
            try:
                catalog = self.server.app.wallpapers.publish_catalog(data)
            except ValueError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
                return
            except OSError:
                _LOGGER.exception("Could not publish wallpaper catalog")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "壁纸目录发布失败"})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, **catalog})
            return

        if path.startswith("/admin/api/feedback/"):
            self._handle_feedback_update(path[len("/admin/api/feedback/"):])
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})

    def do_PATCH(self) -> None:
        if not self._admin_origin_allowed():
            return
        path = urlparse(self.path).path
        if path.startswith("/admin/api/feedback/"):
            self._handle_feedback_update(path[len("/admin/api/feedback/"):])
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})

    def do_DELETE(self) -> None:
        if not self._admin_origin_allowed():
            return
        path = urlparse(self.path).path
        if path.startswith("/admin/api/hd-packs/"):
            if not self._require_admin():
                return
            pet_id = unquote(path[len("/admin/api/hd-packs/"):]).strip()
            packs = self.server.app.hd_packs.delete_pack(pet_id, self._public_base_url())
            self._send_json(HTTPStatus.OK, {"ok": True, "packs": packs})
            return
        if path.startswith("/admin/api/addon-packs/"):
            if not self._require_admin():
                return
            raw_key = unquote(path.removeprefix("/admin/api/addon-packs/")).strip("/")
            pet_id, sep, addon_id = raw_key.partition("/")
            if not sep or not pet_id or not addon_id or "/" in addon_id:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "路径格式应为 /admin/api/addon-packs/<pet_id>/<addon_id>"})
                return
            packs = self.server.app.addon_packs.delete_pack(pet_id, addon_id, self._public_base_url())
            self._send_json(HTTPStatus.OK, {"ok": True, "packs": packs})
            return
        if path.startswith("/admin/api/music-packs/"):
            if not self._require_admin():
                return
            pack_id = unquote(path.removeprefix("/admin/api/music-packs/")).strip("/")
            packs = self.server.app.music_packs.delete_pack(pack_id, self._public_base_url())
            self._send_json(HTTPStatus.OK, {"ok": True, "packs": packs})
            return
        if path.startswith("/admin/api/pet-store/"):
            if not self._require_admin():
                return
            pet_id, tier_separator, tier = unquote(path.removeprefix("/admin/api/pet-store/")).partition("/")
            store = self.server.app.pet_store
            base_url = self._public_base_url()
            try:
                if tier_separator:
                    pets = store.delete_variant(pet_id, tier, base_url)
                else:
                    pets = store.delete_pet(pet_id, base_url)
            except ValueError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
                return
            except OSError:
                _LOGGER.exception("Could not delete pet store entry")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "灵伴删除失败"})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "pets": pets})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})

    def do_PUT(self) -> None:
        if not self._admin_origin_allowed():
            return
        path = urlparse(self.path).path
        for route, preview in (("preview", True), ("upload", False)):
            prefix = f"/admin/api/pet-store/{route}/"
            if path.startswith(prefix):
                self._handle_pet_store_upload(unquote(path.removeprefix(prefix)), preview=preview)
                return
        if path.startswith("/admin/api/release/object/"):
            if not self._require_admin():
                return
            digest = unquote(path.removeprefix("/admin/api/release/object/")).lower()
            raw_len = self.headers.get("Content-Length", "").strip()
            if not raw_len.isascii() or not raw_len.isdecimal():
                self._send_json(HTTPStatus.LENGTH_REQUIRED, {"ok": False, "error": "缺少 Content-Length"})
                return
            try:
                length = int(raw_len)
                limit = self.server.app.config.max_upload_mb * 1024 * 1024
                self.server.app.releases.save_object(digest, self.rfile, length, limit)
            except OverflowError as error:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": str(error)})
                return
            except ValueError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "sha256": digest, "size_bytes": length})
            return
        if path.startswith("/admin/api/wallpapers/upload/"):
            if not self._require_admin():
                return
            filename = unquote(path.removeprefix("/admin/api/wallpapers/upload/"))
            raw_len = self.headers.get("Content-Length", "").strip()
            if not (raw_len.isascii() and raw_len.isdecimal() and len(raw_len) <= 20):
                self._send_json(HTTPStatus.LENGTH_REQUIRED, {"ok": False, "error": "缺少 Content-Length"})
                return
            content_length = int(raw_len)
            try:
                info = self.server.app.wallpapers.save_upload_stream(
                    filename, self.rfile, content_length, MAX_WALLPAPER_UPLOAD_BYTES
                )
            except OverflowError as error:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": str(error)})
                return
            except ValueError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
                return
            except OSError:
                _LOGGER.exception("Could not save wallpaper upload")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "壁纸上传失败"})
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    **info,
                    "download_url": f"{self._public_base_url()}/downloads/wallpapers/{info['filename']}",
                },
            )
            return
        if path.startswith("/admin/api/hd-packs/upload/"):
            if not self._require_admin():
                return
            filename = unquote(path[len("/admin/api/hd-packs/upload/"):])
            raw_len = self.headers.get("Content-Length", "").strip()
            if not (raw_len.isascii() and raw_len.isdecimal() and len(raw_len) <= 20):
                self._send_json(HTTPStatus.LENGTH_REQUIRED, {"ok": False, "error": "缺少 Content-Length"})
                return
            content_length = int(raw_len)
            max_bytes = max(1024, self.server.app.config.max_upload_mb) * 1024 * 1024
            try:
                info = self.server.app.hd_packs.save_upload_stream(
                    filename, self.rfile, content_length, max_bytes
                )
            except OverflowError as error:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": str(error)})
                return
            except ValueError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    **info,
                    "download_url": f"{self._public_base_url()}/downloads/hd-packs/{info['filename']}",
                },
            )
            return
        if path.startswith("/admin/api/addon-packs/upload/"):
            if not self._require_admin():
                return
            filename = unquote(path.removeprefix("/admin/api/addon-packs/upload/"))
            raw_len = self.headers.get("Content-Length", "").strip()
            if not (raw_len.isascii() and raw_len.isdecimal() and len(raw_len) <= 20):
                self._send_json(HTTPStatus.LENGTH_REQUIRED, {"ok": False, "error": "缺少 Content-Length"})
                return
            content_length = int(raw_len)
            max_bytes = self.server.app.config.max_upload_mb * _MIB
            try:
                info = self.server.app.addon_packs.save_upload_stream(
                    filename, self.rfile, content_length, max_bytes
                )
            except OverflowError as error:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": str(error)})
                return
            except ValueError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    **info,
                    "download_url": f"{self._public_base_url()}/downloads/addon-packs/{info['filename']}",
                },
            )
            return
        if path.startswith("/admin/api/music-packs/upload/"):
            if not self._require_admin():
                return
            filename = unquote(path.removeprefix("/admin/api/music-packs/upload/"))
            raw_len = self.headers.get("Content-Length", "").strip()
            if not (raw_len.isascii() and raw_len.isdecimal() and len(raw_len) <= 20):
                self._send_json(HTTPStatus.LENGTH_REQUIRED, {"ok": False, "error": "缺少 Content-Length"})
                return
            content_length = int(raw_len)
            max_bytes = max(1024, self.server.app.config.max_upload_mb) * 1024 * 1024
            try:
                info = self.server.app.music_packs.save_upload_stream(
                    filename, self.rfile, content_length, max_bytes
                )
            except OverflowError as error:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": str(error)})
                return
            except ValueError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    **info,
                    "download_url": f"{self._public_base_url()}/downloads/music-packs/{info['filename']}",
                },
            )
            return
        if path.startswith("/admin/api/release/upload/"):
            if not self._require_admin():
                return
            filename = unquote(path[len("/admin/api/release/upload/"):])
            raw_len = self.headers.get("Content-Length", "").strip()
            if not (raw_len.isascii() and raw_len.isdecimal() and len(raw_len) <= 20):
                self._send_json(HTTPStatus.LENGTH_REQUIRED, {"ok": False, "error": "缺少 Content-Length"})
                return
            content_length = int(raw_len)
            max_bytes = self.server.app.config.max_upload_mb * 1024 * 1024
            try:
                info = self.server.app.releases.save_upload_stream(
                    filename, self.rfile, content_length, max_bytes
                )
            except OverflowError as error:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": str(error)})
                return
            except ValueError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    **info,
                    "download_url": f"{self._public_base_url()}/downloads/{info['filename']}",
                },
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})

    def _handle_pet_store_upload(self, filename: str, *, preview: bool) -> None:
        if not self._require_admin():
            return
        raw_len = self.headers.get("Content-Length", "").strip()
        if not raw_len.isascii() or not raw_len.isdecimal():
            self._send_json(HTTPStatus.LENGTH_REQUIRED, {"ok": False, "error": "缺少 Content-Length"})
            return
        max_bytes = MAX_PET_PREVIEW_BYTES if preview else self.server.app.config.max_upload_mb * 1024 * 1024
        try:
            info = self.server.app.pet_store.save_upload_stream(
                filename, self.rfile, int(raw_len), max_bytes, preview=preview
            )
        except _CLIENT_DISCONNECTS:
            raise
        except OverflowError as error:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": str(error)})
            return
        except ValueError as error:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
            return
        except OSError:
            _LOGGER.exception("Could not save pet store upload")
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "灵伴商店上传失败"})
            return
        base_url = self._public_base_url()
        if preview:
            info["preview_url"] = self.server.app.pet_store.preview_url(base_url, filename, info["sha256"])
        else:
            info["download_url"] = f"{base_url}/downloads/pet-store/{filename}"
        self._send_json(HTTPStatus.OK, {"ok": True, **info})

    def _handle_release_files(self, path: str) -> None:
        if not self._require_admin():
            return
        files_post = path == "/admin/api/release/files"
        data = self._read_json_body(MAX_RELEASE_FILES_BODY_BYTES if files_post else MAX_RELEASE_HASH_BODY_BYTES)
        if data is None:
            return
        releases = self.server.app.releases
        try:
            if files_post:
                self._send_json(HTTPStatus.OK, {"ok": True, "manifest": releases.save_files(data)})
                return
            hashes = _release_hashes(data.get("hashes"))
            self._send_json(HTTPStatus.OK, {"ok": True, "missing": releases.missing_objects(hashes)})
        except ValueError as error:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(error)})
            return

    def _serve_download(self, filename: str) -> None:
        self._serve_open_file(self.server.app.releases.open_download(filename), filename, "安装包不存在")

    def _serve_file_path(self, file_path: Path | None, missing_message: str) -> None:
        try:
            handle = file_path.open("rb") if file_path is not None else None
        except FileNotFoundError:
            handle = None
        self._serve_open_file(handle, file_path.name if file_path is not None else "", missing_message)

    def _serve_open_file(
        self, handle: BinaryIO | None, filename: str, missing_message: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        if handle is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": missing_message})
            return
        with handle:
            self._serve_file(handle, filename, extra_headers)

    def _serve_file(
        self, handle: BinaryIO, filename: str, extra_headers: dict[str, str] | None = None,
    ) -> None:
        size = os.fstat(handle.fileno()).st_size
        start = 0
        end = size - 1
        status = HTTPStatus.OK
        range_header = self.headers.get("Range", "").strip()
        if_range = self.headers.get("If-Range")
        if range_header and (if_range is None or if_range == (extra_headers or {}).get("ETag")):
            match = _RANGE_RE.fullmatch(range_header)
            if match:
                raw_start, raw_end = match.groups()
                if raw_start:
                    start = int(raw_start)
                    if raw_end:
                        end = min(end, int(raw_end))
                elif raw_end:
                    start = max(0, size - int(raw_end))
            if not match or not any(match.groups()) or start > end:
                self._send_bytes(
                    HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                    b"",
                    "application/octet-stream",
                    {"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
                )
                return
            status = HTTPStatus.PARTIAL_CONTENT

        length = max(0, end - start + 1) if size > 0 else 0
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD" or length == 0:
            return
        handle.seek(start)
        remaining = length
        while remaining > 0:
            chunk = handle.read(min(STREAM_CHUNK_BYTES, remaining))
            if not chunk:
                break
            self.wfile.write(chunk)
            remaining -= len(chunk)

    def _handle_feedback_submit(self) -> None:
        client_ip = self._client_ip()
        if not self.server.app.feedback_limiter.allow(client_ip):
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"ok": False, "error": "提交过于频繁，请稍后再试。"},
            )
            return
        data = self._read_json_body(MAX_FEEDBACK_BODY_BYTES)
        if data is None:
            return
        category = str(data.get("category", "other") or "other").strip().lower()
        if category not in VALID_CATEGORIES:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "无效的反馈类型"})
            return
        content = str(data.get("content", "") or "").strip()
        if not content:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "反馈内容不能为空"})
            return
        if len(content) > 4000:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "反馈内容不能超过 4000 字"})
            return
        contact = str(data.get("contact", "") or "").strip()[:200]
        app_version = str(data.get("app_version", "") or "").strip()[:40]
        os_info = str(data.get("os_info", "") or "").strip()[:200]
        pet_id = str(data.get("pet_id", "") or "").strip()[:64]
        extra_info = str(data.get("extra_info", "") or "").strip()[:12000]

        created = self.server.app.feedback.create(
            category=category,
            content=content,
            contact=contact,
            app_version=app_version,
            os_info=os_info,
            pet_id=pet_id,
            extra_info=extra_info,
            client_ip=client_ip,
        )
        self._send_json(HTTPStatus.CREATED, {"ok": True, **created})

    def _handle_admin_login(self) -> None:
        configured = self.server.app.config.admin_password
        if not configured:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "error": "服务端尚未配置管理员口令 (COMPANION_ADMIN_PASSWORD)"},
            )
            return
        client_ip = self._client_ip()
        if self.server.app.login_limiter.is_blocked(client_ip):
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"ok": False, "error": "错误次数过多，请 15 分钟后再试"},
            )
            return
        data = self._read_json_body(4096)
        if data is None:
            return
        candidate = data.get("password")
        try:
            accepted = isinstance(candidate, str) and hmac.compare_digest(candidate.encode("utf-8"), configured.encode("utf-8"))
        except UnicodeEncodeError:
            accepted = False
        if not accepted:
            self.server.app.login_limiter.record_failure(client_ip)
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "管理员口令错误"})
            return
        self.server.app.login_limiter.reset(client_ip)
        token = self.server.app.sessions.issue()
        self._send_json(
            HTTPStatus.OK,
            {"ok": True},
            {
                "Set-Cookie": (
                    f"{SESSION_COOKIE_NAME}={token}; HttpOnly; SameSite=Lax; "
                    f"Path=/admin; Max-Age={SESSION_TTL_SECONDS}{self._secure_cookie_attribute()}"
                )
            },
        )

    def _handle_feedback_update(self, raw_id: str) -> None:
        if not self._require_admin():
            return
        if not (raw_id.isascii() and raw_id.isdecimal() and len(raw_id) <= 20):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "无效的反馈编号"})
            return
        data = self._read_json_body(16384)
        if data is None:
            return
        status = data.get("status")
        if status is not None:
            status = str(status).strip().lower()
            if status not in VALID_STATUSES:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "无效的状态值"})
                return
        admin_note = data.get("admin_note")
        if admin_note is not None:
            admin_note = str(admin_note).strip()[:2000]
        updated = self.server.app.feedback.update(
            int(raw_id), status=status, admin_note=admin_note
        )
        if updated is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "反馈记录不存在"})
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "item": updated})


def create_server(config: ServerConfig) -> CompanionHTTPServer:
    app = CompanionServerApp(config)
    return CompanionHTTPServer((config.host, config.port), app)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="DesktopCompanion update & feedback server")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args(argv)

    cfg = ServerConfig.from_env()
    if args.host is not None or args.port is not None or args.data_dir is not None:
        cfg = replace(
            cfg,
            host=args.host or cfg.host,
            port=args.port if args.port is not None else cfg.port,
            data_dir=Path(args.data_dir).resolve() if args.data_dir else cfg.data_dir,
        )

    server = create_server(cfg)
    _LOGGER.info(
        "DesktopCompanion server listening on %s:%s (data_dir=%s)",
        cfg.host,
        cfg.port,
        cfg.data_dir,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
