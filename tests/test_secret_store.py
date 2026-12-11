import json
import sys
import traceback
from datetime import datetime
from pathlib import Path

import pytest

from shiyi_desktop_pet import secret_store
from shiyi_desktop_pet.diagnostic_redaction import (
    clear_registered_secrets,
    redact_sensitive_text,
    registered_secrets_snapshot,
)
from shiyi_desktop_pet.secret_store import (
    SecretRecord,
    SecretStoreCorruptError,
    SecretStoreInputError,
    SecretStoreWriteError,
    SessionSecretStore,
    WindowsSecretStore,
    create_default_secret_store,
    normalize_origin,
)
from shiyi_desktop_pet.settings import AppSettings, SettingsStore


_ORIGIN = "https://models.example"
_CANARY = "synthetic-M1-canary-xbf987"
_ROTATED = "synthetic-M1-rotation-jrz234"


@pytest.fixture
def windows_store(tmp_path):
    if sys.platform != "win32":
        pytest.skip("requires Windows DPAPI")
    store = WindowsSecretStore(tmp_path / "secrets")
    yield store
    store.delete_secret("example")
    store.delete_secret("different-provider")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("HTTPS://MODELS.EXAMPLE:443/v1", _ORIGIN),
        ("http://localhost:11434/v1", "http://localhost:11434"),
        ("http://127.0.0.1:80/v1", "http://127.0.0.1"),
        ("https://[2001:0db8:0:0:0:0:0:1]:443/v1", "https://[2001:db8::1]"),
        ("https://xn--bcher-kva.example.", "https://xn--bcher-kva.example."),
    ],
)
def test_origin_normalizes_scheme_host_and_port(value, expected):
    assert normalize_origin(value) == expected
    assert normalize_origin(expected) == expected


@pytest.mark.parametrize(
    "value",
    [
        "https://user:password@models.example",
        "https://models.example?key=synthetic",
        "https://models.example/#synthetic",
        "https://models.example\\@other.example",
        "https://models.example\t",
        "https://%6dodels.example",
        "https://K.example",
        "https://models.example:",
        "https://models.example:0",
        "https://models.example:65536",
        "https://[::1]suffix",
        "https://[fe80::1%25scope]",
        "//models.example",
        "file:///models.example",
    ],
)
def test_origin_rejects_ambiguous_or_credential_bearing_input(value):
    with pytest.raises(SecretStoreInputError, match="Invalid credential origin") as caught:
        normalize_origin(value)
    assert value not in str(caught.value)


def test_session_store_scopes_rotates_and_removes_credentials():
    store = SessionSecretStore()
    assert store.list_keys() == ()
    assert store.get_secret("example", origin=_ORIGIN) is None
    store.set_secret("example", _CANARY, origin="HTTPS://MODELS.EXAMPLE:443/v1")

    clear_registered_secrets()
    assert store.get_secret("example", origin=_ORIGIN) == _CANARY
    assert _CANARY not in redact_sensitive_text(_CANARY)
    assert store.has_secret("example", origin=_ORIGIN)
    assert store.has_secret("example")
    assert not store.has_secret("other", origin=_ORIGIN)
    assert not store.has_secret("example", origin="http://models.example")
    assert not store.has_secret("example", origin="https://models.example:444")
    assert not store.has_secret("example", origin="https://models.example.")
    assert not store.has_secret("example", origin="https://other.example")
    assert store.list_keys() == ("example",)
    assert _CANARY in registered_secrets_snapshot()

    store.set_secret("example", _ROTATED, origin="https://other.example")
    assert store.get_secret("example", origin=_ORIGIN) is None
    assert store.get_secret("example", origin="https://other.example/v1") == _ROTATED
    assert _CANARY not in registered_secrets_snapshot()
    assert _ROTATED in registered_secrets_snapshot()

    store.delete_secret("example", origin=_ORIGIN)
    assert store.has_secret("example", origin="https://other.example")
    store.delete_secret("example")
    store.delete_secret("example")
    assert _ROTATED not in registered_secrets_snapshot()
    assert store.list_keys() == ()


def test_sessions_share_redaction_without_dropping_other_owners():
    first = SessionSecretStore()
    second = SessionSecretStore()
    first.set_secret("one", _CANARY, origin=_ORIGIN)
    first.set_secret("one", _CANARY, origin=_ORIGIN)
    first.set_secret("two", _CANARY, origin=_ORIGIN)
    second.set_secret("one", _CANARY, origin=_ORIGIN)

    first.delete_secret("one")
    first.delete_secret("two")
    assert _CANARY in registered_secrets_snapshot()
    second.delete_secret("one")
    assert _CANARY not in registered_secrets_snapshot()


def test_secret_cannot_be_persisted_in_public_metadata(tmp_path, windows_store):
    secret = "synthetic-metadata-canary"
    for provider_id, origin in ((secret, _ORIGIN), ("example", f"https://{secret}.example")):
        with pytest.raises(SecretStoreInputError) as caught:
            windows_store.set_secret(provider_id, secret, origin=origin)
        assert secret not in str(caught.value)
    assert not (tmp_path / "secrets").exists()


def test_repr_and_input_errors_hide_secret():
    record = SecretRecord(_CANARY, _CANARY, _CANARY, _CANARY)
    assert _CANARY not in repr(record)
    assert record.secret == _CANARY

    store = SessionSecretStore()
    with pytest.raises(SecretStoreInputError) as caught:
        store.set_secret("example", _CANARY + "\ud800", origin=_ORIGIN)
    assert _CANARY not in "".join(traceback.format_exception(caught.value))
    with pytest.raises(SecretStoreInputError):
        store.set_secret("../escape", _CANARY, origin=_ORIGIN)
    assert _CANARY not in registered_secrets_snapshot()
    assert store.list_keys() == ()


def test_session_round_trips_multiline_unicode_secret():
    store = SessionSecretStore()
    secret = _CANARY + "\n密钥"
    store.set_secret("example", secret, origin=_ORIGIN)
    assert store.get_secret("example", origin=_ORIGIN) == secret
    store.delete_secret("example")


def test_factory_falls_back_to_session_when_dpapi_cannot_load(tmp_path, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("DPAPI unavailable")

    monkeypatch.setattr(secret_store.ctypes, "WinDLL", unavailable, raising=False)
    base_dir = tmp_path / "secrets"
    store = create_default_secret_store(base_dir)
    assert isinstance(store, SessionSecretStore)
    store.set_secret("example", _CANARY, origin=_ORIGIN)
    assert store.get_secret("example", origin=_ORIGIN) == _CANARY
    assert not base_dir.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows DPAPI")
def test_factory_falls_back_when_dpapi_is_loaded_but_cannot_encrypt(tmp_path, monkeypatch):
    monkeypatch.setattr(secret_store._WindowsDPAPI, "_transform", lambda *args: None)
    assert isinstance(create_default_secret_store(tmp_path / "secrets"), SessionSecretStore)
    assert not (tmp_path / "secrets").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows DPAPI")
def test_factory_uses_dpapi_and_local_app_data(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    store = create_default_secret_store()
    assert isinstance(store, WindowsSecretStore)
    try:
        store.set_secret("example", _CANARY, origin=_ORIGIN)
        assert len(list((tmp_path / "DesktopCompanion" / "secrets").glob("*.json"))) == 1
    finally:
        store.delete_secret("example")


def test_windows_redaction_registration_outlives_handles_and_tracks_the_file(tmp_path, windows_store):
    base_dir = tmp_path / "secrets"
    windows_store.set_secret("example", _CANARY, origin=_ORIGIN)
    path, = base_dir.iterdir()
    clear_registered_secrets()
    assert _CANARY not in registered_secrets_snapshot()

    returned = create_default_secret_store(base_dir).get_secret("example", origin=_ORIGIN)
    assert returned == _CANARY
    assert returned not in redact_sensitive_text(returned)
    assert windows_store.get_secret("example", origin=_ORIGIN) == _CANARY

    second = WindowsSecretStore(base_dir / ".." / "secrets")
    second.set_secret("example", _ROTATED, origin=_ORIGIN)
    assert _CANARY not in registered_secrets_snapshot()
    assert _ROTATED not in redact_sensitive_text(_ROTATED)

    windows_store.delete_secret("example")
    assert _ROTATED not in registered_secrets_snapshot()
    second.set_secret("example", _CANARY, origin=_ORIGIN)
    path.unlink()
    assert windows_store.get_secret("example", origin=_ORIGIN) is None
    assert _CANARY not in registered_secrets_snapshot()


def test_windows_store_encrypts_rotates_and_leaves_settings_free_of_credentials(tmp_path, windows_store, monkeypatch):
    store = windows_store
    base_dir = tmp_path / "secrets"
    settings_path = tmp_path / "settings.ini"
    original_replace = secret_store.os.replace
    writes = []

    def inspect_pending_envelope(source, destination):
        if Path(destination).parent == base_dir:
            data = Path(source).read_bytes()
            assert _CANARY.encode() not in data and _ROTATED.encode() not in data
            writes.append(data)
        original_replace(source, destination)

    monkeypatch.setattr(secret_store.os, "replace", inspect_pending_envelope)
    store.set_secret("example", _CANARY, origin="HTTPS://MODELS.EXAMPLE:443/v1")
    SettingsStore(settings_path).save(AppSettings())
    path, = base_dir.iterdir()
    metadata = json.loads(path.read_text(encoding="utf-8"))
    assert metadata["provider_id"] == "example"
    assert metadata["origin"] == _ORIGIN
    assert datetime.fromisoformat(metadata["updated_at"]).tzinfo is not None
    assert metadata["ciphertext"]
    assert _CANARY.encode() not in path.read_bytes()
    second = WindowsSecretStore(base_dir)
    assert second.list_keys() == ("example",)
    assert second.get_secret("example", origin=_ORIGIN) == _CANARY
    assert second.has_secret("example")
    assert second.get_secret("example", origin="http://models.example") is None

    store.set_secret("example", _ROTATED, origin=_ORIGIN)
    assert len(writes) == 2 and writes[0] != writes[1]
    assert tuple(base_dir.iterdir()) == (path,)
    assert second.get_secret("example", origin=_ORIGIN) == _ROTATED
    assert _CANARY not in registered_secrets_snapshot()
    assert _ROTATED in registered_secrets_snapshot()
    for artifact in (path, settings_path):
        data = artifact.read_bytes()
        assert _CANARY.encode() not in data
        assert _ROTATED.encode() not in data

    store.delete_secret("example", origin="https://other.example")
    assert path.exists()
    store.delete_secret("example", origin=_ORIGIN)
    assert second.get_secret("example", origin=_ORIGIN) is None
    assert second.list_keys() == ()
    assert _ROTATED not in registered_secrets_snapshot()


def test_windows_store_rejects_rebinding_by_editing_outer_metadata(tmp_path, windows_store):
    store = windows_store
    base_dir = tmp_path / "secrets"
    store.set_secret("example", _CANARY, origin=_ORIGIN)
    path, = base_dir.iterdir()
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["origin"] = "https://other.example"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(SecretStoreCorruptError):
        store.get_secret("example", origin=payload["origin"])

    replacement = WindowsSecretStore(base_dir)
    replacement.set_secret("different-provider", _ROTATED, origin=_ORIGIN)
    other_path, = (candidate for candidate in base_dir.iterdir() if candidate != path)
    other_payload = json.loads(other_path.read_text(encoding="utf-8"))
    other_payload["ciphertext"] = payload["ciphertext"]
    other_path.write_text(json.dumps(other_payload), encoding="utf-8")
    with pytest.raises(SecretStoreCorruptError):
        replacement.get_secret("different-provider", origin=_ORIGIN)


def test_windows_store_reports_corruption_without_exposing_raw_data(tmp_path, windows_store):
    store = windows_store
    store.set_secret("example", _CANARY, origin=_ORIGIN)
    path, = (tmp_path / "secrets").iterdir()
    path.write_text(_CANARY, encoding="utf-8")

    with pytest.raises(SecretStoreCorruptError) as caught:
        store.get_secret("example", origin=_ORIGIN)
    assert _CANARY not in repr(caught.value)
    assert _CANARY not in "".join(traceback.format_exception(caught.value))
    assert path.read_text(encoding="utf-8") == _CANARY
    store.delete_secret("example")
    assert not path.exists()
    assert _CANARY not in registered_secrets_snapshot()


def test_windows_store_handles_failed_dpapi_calls(tmp_path, windows_store, monkeypatch):
    store = windows_store
    store.set_secret("example", _CANARY, origin=_ORIGIN)
    path, = (tmp_path / "secrets").iterdir()
    previous_encrypted_bytes = path.read_bytes()

    with monkeypatch.context() as patch:
        patch.setattr(store._dpapi, "_protect", lambda *args: False)
        patch.setattr(store._dpapi, "_unprotect", lambda *args: False)
        with pytest.raises(SecretStoreWriteError, match="encrypt"):
            store.set_secret("example", _ROTATED, origin=_ORIGIN)
        with pytest.raises(SecretStoreCorruptError, match="decrypt"):
            store.get_secret("example", origin=_ORIGIN)

    assert path.read_bytes() == previous_encrypted_bytes
    assert store.get_secret("example", origin=_ORIGIN) == _CANARY
    assert _CANARY in registered_secrets_snapshot()
    assert _ROTATED not in registered_secrets_snapshot()


def test_windows_store_preserves_old_credential_when_atomic_replacement_fails(
    tmp_path, windows_store, monkeypatch
):
    store = windows_store
    store.set_secret("example", _CANARY, origin=_ORIGIN)
    path, = (tmp_path / "secrets").iterdir()
    previous_encrypted_bytes = path.read_bytes()

    def fail_replace(*args, **kwargs):
        raise OSError(_ROTATED)

    with monkeypatch.context() as patch:
        patch.setattr(secret_store.os, "replace", fail_replace)
        with pytest.raises(SecretStoreWriteError) as caught:
            store.set_secret("example", _ROTATED, origin=_ORIGIN)
        assert _ROTATED not in "".join(traceback.format_exception(caught.value))

    assert tuple(path.parent.iterdir()) == (path,)
    assert path.read_bytes() == previous_encrypted_bytes
    assert store.get_secret("example", origin=_ORIGIN) == _CANARY
    assert _ROTATED not in registered_secrets_snapshot()
