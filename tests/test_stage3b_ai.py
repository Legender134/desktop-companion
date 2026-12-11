import logging
from threading import Event, Lock, current_thread

import pytest

from shiyi_desktop_pet import diagnostic_redaction as redaction, llm_provider, secret_store
from shiyi_desktop_pet.ai_conversation import AIConversationService
from shiyi_desktop_pet.feedback_service import collect_sanitized_log_tail
from shiyi_desktop_pet.llm_provider import OpenAICompatibleProvider
from shiyi_desktop_pet.persona import PetPersonaDefinition
from shiyi_desktop_pet.settings import AppSettings


@pytest.mark.parametrize("phase", ["credential", "connect"])
def test_transport_permits_outlive_cancelled_streams(qtbot, monkeypatch, phase):
    release = [Event() for _ in range(5)]
    entered = []
    lock = Lock()

    def stall():
        with lock:
            index = len(entered)
            entered.append(current_thread())
        assert release[index].wait(5)
        raise OSError("injected end of stalled operation")

    class Store:
        def get_secret(self, *args, **kwargs):
            if phase == "credential":
                stall()
            return None

    if phase == "connect":
        monkeypatch.setattr(llm_provider.HTTPConnection, "connect", lambda _: stall())
    settings = AppSettings(ai_enabled=True, ai_provider_id="custom", ai_base_url="http://localhost", ai_model="fixture")
    service = AIConversationService(
        settings_supplier=lambda: settings,
        provider_factory=lambda p, url: OpenAICompatibleProvider(p, url, Store()),
        resolve_persona=lambda _: PetPersonaDefinition("test"), lookup_instance=lambda _: None,
    )
    try:
        for index in range(4):
            qtbot.waitUntil(lambda: service.submit("pet", str(index)))
            qtbot.waitUntil(lambda: len(entered) == index + 1)
            service.cancel("pet")
            assert not service.snapshot("pet").busy
        qtbot.wait(150)  # Let cancelled outer stream iterators return.
        assert not service.submit("pet", "all four workers still alive")
        assert all(thread.is_alive() for thread in entered)
        release[1].set()
        qtbot.waitUntil(lambda: not entered[1].is_alive())
        qtbot.waitUntil(lambda: service.submit("pet", "one available"))
        qtbot.waitUntil(lambda: len(entered) == 5)
        service.cancel("pet")
        assert not service.submit("pet", "all four again")
        assert not service.snapshot("pet").messages
    finally:
        service.shutdown()
        for event in release:
            event.set()
        for worker in entered:
            worker.join(2)


def test_oversized_secret_record_is_rejected_before_open_or_parse(tmp_path, monkeypatch):
    store = object.__new__(secret_store.WindowsSecretStore)
    file = tmp_path / "record.json"
    with file.open("wb") as stream:
        stream.truncate(secret_store._MAX_RECORD_BYTES + 1)
    monkeypatch.setattr(secret_store.os, "open", lambda *args: pytest.fail("opened oversized credential"))
    monkeypatch.setattr(secret_store.json, "loads", lambda *args: pytest.fail("parsed oversized credential"))
    with pytest.raises(secret_store.SecretStoreCorruptError):
        store._read_record(file)


@pytest.mark.parametrize("limit", ["entries", "records"])
def test_bounded_credential_scan_withholds_unprotected_log_text(tmp_path, monkeypatch, limit):
    store = object.__new__(secret_store.WindowsSecretStore)
    store._base_dir = tmp_path
    if limit == "entries":
        monkeypatch.setattr(secret_store, "_MAX_DIRECTORY_ENTRIES", 2)
    else:
        monkeypatch.setattr(secret_store, "_MAX_RECORDS", 2)
    for i in range(3):
        (tmp_path / (f"{i:064x}.json" if limit == "records" else str(i))).touch()
    monkeypatch.setattr(store, "_read_record", lambda *_: pytest.fail("unbounded scan"))
    try:
        with pytest.raises(secret_store.SecretStoreReadError):
            store.list_keys()
        store.restore_redaction()
        log = tmp_path / "old.log"
        log.write_text("opaque-test-secret")
        assert collect_sanitized_log_tail(log) == ""
        entry = logging.makeLogRecord({"msg": "opaque-test-secret"})
        assert "opaque-test-secret" not in redaction.RedactingFormatter().format(entry)
    finally:
        redaction.set_log_redaction_ready(True)


def test_registration_generation_caches_matcher_and_keeps_per_call_extras(monkeypatch):
    build = redaction._known_secret_pattern
    calls = []
    def count(values):
        calls.append(frozenset(values))
        return build(values)
    monkeypatch.setattr(redaction, "_known_secret_pattern", count)
    known, typed = "stored-AbCd", "AbCd-draft/secret"
    redaction.register_secret(known)
    try:
        assert known not in redaction.redact_sensitive_text(known)
        assert known not in redaction.sanitize_feedback_payload({"content": known})["content"]
        assert len(calls) == 1
        assert redaction.redact_sensitive_text("stored-AbCd-draft/secret", extra_secrets=[typed]) == "[REDACTED_SECRET]"
        assert calls[1:] == [frozenset([typed])]
        assert redaction.redact_sensitive_text(typed) == typed
        assert len(calls) == 2
    finally:
        redaction.unregister_secret(known)
    assert redaction.redact_sensitive_text(known) == known
    assert len(calls) == 3
