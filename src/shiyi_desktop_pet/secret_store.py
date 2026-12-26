"""Origin-bound API credentials for the current Windows user or session."""

from __future__ import annotations

import base64
import ctypes
import ipaddress
import json
import os
import re
import stat
import sys
import weakref
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Protocol
from urllib.parse import urlsplit

from .diagnostic_redaction import bind_store_secret, set_log_redaction_ready
from .product import SETTINGS_DIRECTORY


class SecretStoreError(RuntimeError):
    """Base class for credential errors with fixed, safe messages."""


class SecretStoreInputError(SecretStoreError, ValueError):
    pass


class SecretStoreUnavailableError(SecretStoreError):
    pass


class SecretStoreReadError(SecretStoreError):
    pass


class SecretStoreCorruptError(SecretStoreReadError):
    pass


class SecretStoreWriteError(SecretStoreError):
    pass


@dataclass(frozen=True, slots=True, repr=False)
class SecretRecord:
    provider_id: str
    origin: str
    secret: str
    updated_at: str

    def __repr__(self) -> str:
        return "SecretRecord(<redacted>)"


class SecretStore(Protocol):
    def set_secret(self, provider_id: str, secret: str, *, origin: str) -> None: ...

    def get_secret(self, provider_id: str, *, origin: str) -> str | None: ...

    def delete_secret(self, provider_id: str, *, origin: str | None = None) -> None: ...

    def has_secret(self, provider_id: str, *, origin: str | None = None) -> bool: ...

    def secret_status(self, provider_id: str, *, origin: str) -> tuple[bool, bool]: ...

    def list_keys(self) -> tuple[str, ...]: ...


_PROVIDER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_DEFAULT_PORTS = {"http": 80, "https": 443}
_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_ENTROPY_PREFIX = b"DesktopCompanion/SecretStore/v1\x00"
_DIGEST_SIZE = sha256().digest_size
_MAX_SECRET_BYTES = 4096
_MAX_RECORD_BYTES = 64 * 1024
_MAX_RECORDS = 64
_MAX_DIRECTORY_ENTRIES = 256


def normalize_origin(value: str) -> str:
    """Canonicalize an HTTP(S) origin or a base URL with a path."""
    try:
        if not isinstance(value, str) or any(
            char.isspace() or ord(char) < 32 or ord(char) == 127 or char in "\\?#"
            for char in value
        ):
            raise ValueError
        parsed = urlsplit(value)
        authority = parsed.netloc
        scheme = parsed.scheme
        host = parsed.hostname
        if (
            scheme not in _DEFAULT_PORTS or not host or not authority.isascii()
            or "@" in authority or "%" in authority
        ):
            raise ValueError
        if authority.startswith("["):
            suffix = authority.partition("]")[2]
            if suffix and not suffix.startswith(":"):
                raise ValueError
            host = f"[{ipaddress.IPv6Address(host).compressed}]"
        elif len(host.rstrip(".")) > 253 or not all(
            _DNS_LABEL.fullmatch(label) for label in host.removesuffix(".").split(".")
        ):
            raise ValueError
        port = parsed.port
        if authority.endswith(":") or port == 0:
            raise ValueError
    except ValueError:
        raise SecretStoreInputError("Invalid credential origin.") from None

    if port is None or port == _DEFAULT_PORTS[scheme]:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _validate_provider_id(provider_id: str) -> None:
    if not isinstance(provider_id, str) or not _PROVIDER_ID.fullmatch(provider_id):
        raise SecretStoreInputError("Invalid credential provider ID.")


def _make_record(provider_id: str, secret: str, origin: str) -> SecretRecord:
    _validate_provider_id(provider_id)
    origin = normalize_origin(origin)
    if not isinstance(secret, str) or not 0 < len(secret) <= _MAX_SECRET_BYTES:
        raise SecretStoreInputError("Invalid credential value.")
    # The provider and origin are public envelope metadata.
    if secret in provider_id or secret in origin:
        raise SecretStoreInputError("The credential must not appear in its provider ID or origin.")
    try:
        if len(secret.encode("utf-8")) > _MAX_SECRET_BYTES:
            raise SecretStoreInputError("Invalid credential value.")
    except UnicodeError:
        raise SecretStoreInputError("Invalid credential value.") from None
    return SecretRecord(provider_id, origin, secret, datetime.now(UTC).isoformat())


def _release_session_credentials(owner: object, records: dict[str, SecretRecord]) -> None:
    for provider_id in records:
        bind_store_secret((owner, provider_id), None)


class SessionSecretStore:
    """Keep credentials in memory for the lifetime of this store."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._records: dict[str, SecretRecord] = {}
        self._owner = object()
        weakref.finalize(self, _release_session_credentials, self._owner, self._records)

    def set_secret(self, provider_id: str, secret: str, *, origin: str) -> None:
        record = _make_record(provider_id, secret, origin)
        with self._lock:
            self._records[provider_id] = record
            bind_store_secret((self._owner, provider_id), secret)

    def get_secret(self, provider_id: str, *, origin: str) -> str | None:
        _validate_provider_id(provider_id)
        origin = normalize_origin(origin)
        with self._lock:
            record = self._records.get(provider_id)
            if record is None or record.origin != origin:
                return None
            bind_store_secret((self._owner, provider_id), record.secret)
            return record.secret

    def delete_secret(self, provider_id: str, *, origin: str | None = None) -> None:
        _validate_provider_id(provider_id)
        origin = normalize_origin(origin) if origin is not None else None
        with self._lock:
            record = self._records.get(provider_id)
            if record is not None and (origin is None or record.origin == origin):
                del self._records[provider_id]
                bind_store_secret((self._owner, provider_id), None)

    def has_secret(self, provider_id: str, *, origin: str | None = None) -> bool:
        if origin is not None:
            return self.get_secret(provider_id, origin=origin) is not None
        _validate_provider_id(provider_id)
        with self._lock:
            return provider_id in self._records

    def secret_status(self, provider_id: str, *, origin: str) -> tuple[bool, bool]:
        _validate_provider_id(provider_id)
        canonical = normalize_origin(origin)
        with self._lock:
            record = self._records.get(provider_id)
            if record is None:
                return False, False
            return record.origin == canonical, record.origin != canonical

    def list_keys(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._records))


_BYTE_POINTER = ctypes.POINTER(wintypes.BYTE)


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", _BYTE_POINTER)]


class _WindowsDPAPI:
    def __init__(self) -> None:
        if sys.platform != "win32":
            raise SecretStoreUnavailableError("Windows credential protection is unavailable.")
        try:
            crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._protect = crypt32.CryptProtectData
            self._unprotect = crypt32.CryptUnprotectData
            self._local_free = kernel32.LocalFree
        except (AttributeError, OSError):
            raise SecretStoreUnavailableError("Windows credential protection is unavailable.") from None

        blob_pointer = ctypes.POINTER(_DataBlob)
        self._protect.argtypes = (
            blob_pointer, wintypes.LPCWSTR, blob_pointer, ctypes.c_void_p,
            ctypes.c_void_p, wintypes.DWORD, blob_pointer,
        )
        self._unprotect.argtypes = (
            blob_pointer, ctypes.POINTER(wintypes.LPWSTR), blob_pointer, ctypes.c_void_p,
            ctypes.c_void_p, wintypes.DWORD, blob_pointer,
        )
        self._protect.restype = wintypes.BOOL
        self._unprotect.restype = wintypes.BOOL
        self._local_free.argtypes = (wintypes.HLOCAL,)
        self._local_free.restype = wintypes.HLOCAL

    def _transform(
        self, function: Callable[..., int], data: bytes, entropy: bytes
    ) -> bytes | None:
        input_buffer = ctypes.create_string_buffer(data, len(data))
        entropy_buffer = ctypes.create_string_buffer(entropy, len(entropy))
        source = _DataBlob(len(data), ctypes.cast(input_buffer, _BYTE_POINTER))
        extra = _DataBlob(len(entropy), ctypes.cast(entropy_buffer, _BYTE_POINTER))
        output = _DataBlob()
        try:
            success = function(
                ctypes.byref(source), None, ctypes.byref(extra), None, None,
                _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(output),
            )
            if success and output.pbData and output.cbData:
                return ctypes.string_at(output.pbData, output.cbData)
            return None
        finally:
            ctypes.memset(input_buffer, 0, len(input_buffer))
            if output.pbData:
                ctypes.memset(output.pbData, 0, output.cbData)
                self._local_free(output.pbData)

    def protect(self, data: bytes, entropy: bytes) -> bytes:
        if (protected := self._transform(self._protect, data, entropy)) is None:
            raise SecretStoreWriteError("Windows could not encrypt the credential.")
        return protected

    def unprotect(self, data: bytes, entropy: bytes) -> bytes:
        if (unprotected := self._transform(self._unprotect, data, entropy)) is None:
            raise SecretStoreCorruptError("Windows could not decrypt the credential.")
        return unprotected


def _entropy(provider_id: str, origin: str) -> bytes:
    return sha256(_ENTROPY_PREFIX + provider_id.encode("ascii") + b"\x00" + origin.encode("ascii")).digest()


def _record_filename(provider_id: str) -> str:
    return sha256(provider_id.encode("ascii")).hexdigest() + ".json"


class WindowsSecretStore:
    """Persist encrypted credentials with DPAPI current-user protection."""

    # Keep an origin-checked deletion and its file update together across stores.
    _lock = Lock()

    def __init__(self, base_dir: Path | None = None) -> None:
        if base_dir is None:
            local_app_data = os.environ.get("LOCALAPPDATA")
            if not local_app_data:
                raise SecretStoreUnavailableError("The Windows credential storage directory is unavailable.")
            base_dir = Path(local_app_data) / SETTINGS_DIRECTORY / "secrets"
        try:
            self._base_dir = Path(base_dir).resolve()
        except (OSError, RuntimeError):
            raise SecretStoreUnavailableError("The Windows credential storage directory is unavailable.") from None
        self._dpapi = _WindowsDPAPI()
        self._status_cache: dict[str, tuple[tuple[int, ...] | None, str | None]] = {}

    def set_secret(self, provider_id: str, secret: str, *, origin: str) -> None:
        record = _make_record(provider_id, secret, origin)
        entropy = _entropy(provider_id, record.origin)
        plain = secret.encode("utf-8")
        protected = self._dpapi.protect(sha256(entropy + plain).digest() + plain, entropy)
        payload = {
            "provider_id": provider_id,
            "origin": record.origin,
            "updated_at": record.updated_at,
            "ciphertext": base64.b64encode(protected).decode("ascii"),
        }
        path = self._base_dir / _record_filename(provider_id)
        with self._lock:
            self._write_record(path, payload)
            self._status_cache.pop(provider_id, None)
            bind_store_secret(path, secret)

    def _write_record(self, path: Path, payload: dict[str, str]) -> None:
        temporary_path = None
        try:
            self._base_dir.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._base_dir, suffix=".tmp", delete=False
            ) as stream:
                temporary_path = Path(stream.name)
                json.dump(payload, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_path, path)
            temporary_path = None
        except OSError:
            raise SecretStoreWriteError("Could not save the encrypted credential.") from None
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    # A leftover temporary file contains only encrypted data.
                    pass

    def _read_record(self, path: Path) -> tuple[str, str, bytes] | None:
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_RECORD_BYTES
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise SecretStoreCorruptError("Invalid encrypted credential record.")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(path, flags), "rb") as stream:
                opened = os.fstat(stream.fileno())
                if not os.path.samestat(info, opened) or opened.st_size > _MAX_RECORD_BYTES:
                    raise SecretStoreCorruptError("Invalid encrypted credential record.")
                data = stream.read(_MAX_RECORD_BYTES + 1)
            if len(data) > _MAX_RECORD_BYTES:
                raise SecretStoreCorruptError("Invalid encrypted credential record.")
            raw = data.decode("utf-8")
        except FileNotFoundError:
            bind_store_secret(path, None)
            return None
        except UnicodeError:
            raise SecretStoreCorruptError("Invalid encrypted credential record.") from None
        except OSError:
            raise SecretStoreReadError("Could not read the encrypted credential.") from None
        try:
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError
            provider_id = payload["provider_id"]
            origin = payload["origin"]
            _validate_provider_id(provider_id)
            if _record_filename(provider_id) != path.name or normalize_origin(origin) != origin:
                raise ValueError
            updated_at = datetime.fromisoformat(payload["updated_at"])
            ciphertext = base64.b64decode(payload["ciphertext"], validate=True)
            if updated_at.tzinfo is None or not ciphertext:
                raise ValueError
        except (KeyError, RecursionError, TypeError, ValueError):
            raise SecretStoreCorruptError("Invalid encrypted credential record.") from None
        return provider_id, origin, ciphertext

    def _unprotect(self, provider_id: str, origin: str, ciphertext: bytes) -> str:
        entropy = _entropy(provider_id, origin)
        payload = self._dpapi.unprotect(ciphertext, entropy)
        digest, plain = payload[:_DIGEST_SIZE], payload[_DIGEST_SIZE:]
        # DPAPI can report success with corrupted output, so verify its plaintext.
        if not 0 < len(plain) <= _MAX_SECRET_BYTES or not compare_digest(digest, sha256(entropy + plain).digest()):
            raise SecretStoreCorruptError("Invalid decrypted credential record.")
        try:
            secret = plain.decode("utf-8")
        except UnicodeError:
            raise SecretStoreCorruptError("Invalid decrypted credential record.") from None
        return secret

    def get_secret(self, provider_id: str, *, origin: str) -> str | None:
        return self._get_secret(provider_id, normalize_origin(origin))

    def _get_secret(self, provider_id: str, origin: str | None) -> str | None:
        _validate_provider_id(provider_id)
        path = self._base_dir / _record_filename(provider_id)
        with self._lock:
            record = self._read_record(path)
            if record is None:
                return None
            record_provider, record_origin, ciphertext = record
            if record_provider != provider_id or (origin is not None and record_origin != origin):
                return None
            secret = self._unprotect(provider_id, record_origin, ciphertext)
            bind_store_secret(path, secret)
            return secret

    def delete_secret(self, provider_id: str, *, origin: str | None = None) -> None:
        _validate_provider_id(provider_id)
        path = self._base_dir / _record_filename(provider_id)
        with self._lock:
            if origin is not None:
                origin = normalize_origin(origin)
                record = self._read_record(path)
                if record is not None:
                    if record[:2] != (provider_id, origin):
                        return
                    self._unprotect(provider_id, origin, record[2])
            try:
                path.unlink(missing_ok=True)
            except OSError:
                raise SecretStoreWriteError("Could not remove the encrypted credential.") from None
            self._status_cache.pop(provider_id, None)
            bind_store_secret(path, None)

    @staticmethod
    def _record_generation(path: Path) -> tuple[int, ...] | None:
        # Atomic replacements, including those from other stores, change file identity.
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            raise SecretStoreReadError("Could not read the encrypted credential.") from None
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                info.st_mode, getattr(info, "st_file_attributes", 0))

    def _status_origin(self, provider_id: str) -> str | None:
        _validate_provider_id(provider_id)
        path = self._base_dir / _record_filename(provider_id)
        with self._lock:
            generation = self._record_generation(path)
            cached = self._status_cache.get(provider_id)
            if cached is not None and cached[0] == generation:
                return cached[1]
            self._status_cache.pop(provider_id, None)
            record = self._read_record(path)
            stored = None
            if record is not None:
                if record[0] != provider_id:
                    raise SecretStoreCorruptError("Invalid encrypted credential record.")
                bind_store_secret(path, self._unprotect(*record))
                stored = record[1]
            if len(self._status_cache) >= _MAX_RECORDS:
                self._status_cache.pop(next(iter(self._status_cache)))
            self._status_cache[provider_id] = generation, stored
            return stored

    def secret_status(self, provider_id: str, *, origin: str) -> tuple[bool, bool]:
        """UI metadata only. Credential use always reads and authenticates the record."""
        canonical = normalize_origin(origin)
        stored = self._status_origin(provider_id)
        return stored == canonical, stored is not None and stored != canonical

    def has_secret(self, provider_id: str, *, origin: str | None = None) -> bool:
        canonical = normalize_origin(origin) if origin is not None else None
        stored = self._status_origin(provider_id)
        return stored is not None and (canonical is None or stored == canonical)

    def _record_paths(self) -> list[Path]:
        try:
            paths = []
            with os.scandir(self._base_dir) as entries:
                for count, entry in enumerate(entries, 1):
                    if count > _MAX_DIRECTORY_ENTRIES:
                        raise SecretStoreReadError("Credential directory exceeds the scan limit.")
                    if re.fullmatch(r"[0-9a-f]{64}\.json", entry.name):
                        if len(paths) >= _MAX_RECORDS:
                            raise SecretStoreReadError("Credential directory exceeds the record limit.")
                        paths.append(Path(entry.path))
            return paths
        except FileNotFoundError:
            return []
        except OSError:
            raise SecretStoreReadError("Could not list encrypted credentials.") from None

    def list_keys(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(record[0] for path in self._record_paths()
                                if (record := self._read_record(path)) is not None))

    def restore_redaction(self) -> None:
        """Protect feedback and logs even before the first chat after a restart."""
        with self._lock:
            set_log_redaction_ready(False)
            try:
                paths = self._record_paths()
            except SecretStoreReadError:
                return
            complete = True
            for path in paths:
                try:
                    record = self._read_record(path)
                    if record is not None:
                        bind_store_secret(path, self._unprotect(*record))
                except (SecretStoreError, OSError):
                    complete = False
            set_log_redaction_ready(complete)


def create_default_secret_store(base_dir: Path | None = None) -> SecretStore:
    """Prefer current-user DPAPI when it can complete a round trip."""
    set_log_redaction_ready(False)
    try:
        store = WindowsSecretStore(base_dir)
        probe = b"DesktopCompanion credential protection check"
        protected = store._dpapi.protect(probe, _ENTROPY_PREFIX)
        if store._dpapi.unprotect(protected, _ENTROPY_PREFIX) == probe:
            store.restore_redaction()
            return store
    except (SecretStoreUnavailableError, SecretStoreWriteError, SecretStoreCorruptError):
        pass
    # If no persistent records exist, a session-only backend can safely log.
    directory = base_dir
    if directory is None and (local := os.environ.get("LOCALAPPDATA")):
        directory = Path(local) / SETTINGS_DIRECTORY / "secrets"
    if directory is not None:
        try:
            with os.scandir(directory) as entries:
                set_log_redaction_ready(next(entries, None) is None)
        except FileNotFoundError:
            set_log_redaction_ready(True)
        except OSError:
            pass
    elif os.name != "nt":
        set_log_redaction_ready(True)
    return SessionSecretStore()
