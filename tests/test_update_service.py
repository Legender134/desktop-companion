from __future__ import annotations

import hashlib
import io
import json
from dataclasses import replace
import threading
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from shiyi_desktop_pet import _pack_archive_io, update_service
from shiyi_desktop_pet._release_signing import public_key_from_seed, sign_release_manifest


def test_pinned_keys_enforce_signatures_with_legacy_callers(monkeypatch):
    body = json.dumps({"version": "4.0.0", "download_url": "/downloads/setup.exe"}).encode()

    def open_response(*args, **kwargs):
        return io.BytesIO(body)

    server_url = "https://example.test"
    monkeypatch.setattr(update_service, "RELEASE_SIGNING_PUBLIC_KEYS", {"release-key": "00" * 32})
    with pytest.raises(ValueError, match="签名"):
        update_service.fetch_latest_manifest(server_url, opener=open_response, require_signature=False)

    release = update_service.fetch_latest_manifest(server_url, opener=open_response, public_keys={})
    assert release.download_url == server_url + "/downloads/setup.exe"


def test_controller_applies_signature_policy_to_injected_fetcher(qtbot):
    controller = update_service.UpdateController(
        current_version="3.0.0",
        manifest_fetcher=lambda _: update_service.ReleaseManifest(version="4.0.0"),
        public_keys={},
        require_signature=True,
    )
    try:
        assert controller.check_for_updates()
        qtbot.waitUntil(lambda: controller.snapshot.phase == "error", timeout=1000)
        assert "签名" in controller.snapshot.message
        assert controller.snapshot.release is None
    finally:
        controller.shutdown()


def test_installer_removes_partial_download_when_free_space_drops(tmp_path, monkeypatch):
    chunk_size = 64 * 1024
    data = b"a" * (chunk_size + 1)
    release = update_service.ReleaseManifest(
        version="4.0.0",
        download_url="https://example.test/setup.exe",
        sha256=hashlib.sha256(data).hexdigest(),
    )
    free_space = iter((chunk_size, chunk_size, 0))
    monkeypatch.setattr(_pack_archive_io.shutil, "disk_usage", lambda _: SimpleNamespace(free=next(free_space)))
    progress = []

    with pytest.raises(ValueError, match="磁盘空间不足"):
        update_service.download_and_verify_installer(
            release,
            tmp_path,
            opener=lambda *args, **kwargs: io.BytesIO(data),
            progress_cb=lambda downloaded, total: progress.append(downloaded),
        )
    assert progress == [chunk_size]
    assert list(tmp_path.iterdir()) == []


def _signed_delta(tmp_path, contents):
    server = "https://example.test"
    install_dir = tmp_path / "install"
    install_dir.mkdir()
    (install_dir / "DesktopCompanion.exe").write_bytes(b"old")
    objects = {hashlib.sha256(data).hexdigest(): data for data in contents.values()}
    files = [
        {"path": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        for name, data in contents.items()
    ]
    version = "4.0.0"
    files_json = json.dumps({"version": version, "files": files}).encode()
    seed = bytes(range(32))
    manifest = sign_release_manifest({
        "version": version,
        "min_supported_version": "",
        "mandatory": False,
        "filename": "setup.exe",
        "sha256": "a" * 64,
        "size_bytes": 1000000,
        "files_manifest_sha256": hashlib.sha256(files_json).hexdigest(),
        "files_manifest_url": "/api/v1/update/files",
        "delta_available": False,
        "cas_objects_available": True,
        "delta_url": "/api/v1/update/delta",
        "cas_objects_url_template": "/api/v1/update/objects/{sha256}",
    }, seed.hex(), key_id="test")
    release = update_service.ReleaseManifest.from_dict(manifest, server_url=server)
    verified_files = update_service.fetch_release_files(
        release,
        opener=lambda *args, **kwargs: io.BytesIO(files_json),
        public_keys={"test": public_key_from_seed(seed).hex()},
        require_signature=True,
    )
    plan = update_service.compute_delta_plan(
        install_dir, verified_files, target_version=version, staging_dir=tmp_path / "delta-test",
    )
    return release, plan, objects


def test_delta_download_stages_deduplicated_objects_with_four_workers(tmp_path, monkeypatch):
    contents = {
        "DesktopCompanion.exe": b"a" * (64 * 1024 + 1),
        "assets/copy.exe": b"a" * (64 * 1024 + 1),
        "assets/one.bin": b"one",
        "assets/two.bin": b"two",
        "assets/empty.bin": b"",
    }
    release, plan, objects = _signed_delta(tmp_path, contents)
    assert release.delta_available is False and release.cas_objects_available is True
    assert release.cas_objects_url_template == "https://example.test/api/v1/update/objects/{sha256}"
    requests = []
    workers = threading.Barrier(4, timeout=3)

    def opener(request, *, timeout):
        assert request.get_method() == "GET"
        digest = request.full_url.removeprefix("https://example.test/api/v1/update/objects/")
        requests.append(digest)
        workers.wait()
        return io.BytesIO(objects[digest])

    monkeypatch.setattr(update_service, "time", SimpleNamespace(monotonic=lambda: 1.0))
    progress = []
    stage = update_service.download_delta_update(release, plan, opener=opener, progress_cb=lambda a, b: progress.append((a, b)))

    assert sorted(requests) == sorted(objects)
    assert len(progress) == 1
    assert 0 < progress[0][0] <= progress[0][1] == plan.download_bytes
    assert {path: (stage / "payload" / path).read_bytes() for path in contents} == contents
    apply_plan = json.loads((stage / "apply_plan.json").read_text(encoding="utf-8"))
    assert apply_plan["changed_files"] == list(plan.changed_files)
    assert set(apply_plan["managed_paths"]) == set(contents)
    assert not (stage / "patch.zip").exists()
    assert (plan.install_dir / "DesktopCompanion.exe").read_bytes() == b"old"


@pytest.mark.parametrize("corrupt", [b"bad", b"", b"new bytes"])
def test_direct_delta_rejects_corrupt_objects_without_legacy_fallback(tmp_path, corrupt):
    release, plan, _ = _signed_delta(tmp_path, {"DesktopCompanion.exe": b"new"})

    def opener(request, *, timeout):
        assert request.get_method() == "GET"
        return io.BytesIO(corrupt)

    with pytest.raises(ValueError, match="SHA-256|大小"):
        update_service.download_delta_update(release, plan, opener=opener)
    assert not plan.staging_dir.exists()


@pytest.mark.parametrize(("fields", "expected"), [
    ({}, False),
    ({"cas_objects_url_template": "/api/v1/update/objects/{sha256}"}, True),
    ({"cas_objects_url_template": "/api/v1/update/objects/{sha256}", "cas_objects_available": False}, False),
])
def test_cas_capability_uses_template_only_when_availability_is_omitted(fields, expected):
    release = update_service.ReleaseManifest.from_dict(
        {"version": "4.0", "delta_available": True, **fields}, server_url="https://example.test",
    )
    assert release.cas_objects_available is expected
    assert release.supports_cas_objects is expected


def test_delta_with_explicitly_unavailable_cas_never_opens_a_request(tmp_path):
    release, plan, _ = _signed_delta(tmp_path, {"DesktopCompanion.exe": b"new"})
    with pytest.raises(ValueError, match="模板不可用"):
        update_service.download_delta_update(
            replace(release, cas_objects_available=False), plan,
            opener=lambda *_args, **_kwargs: pytest.fail("Unavailable CAS must not be called"),
        )
    assert not plan.staging_dir.exists()


@pytest.mark.parametrize("status", [404, 405, 503])
def test_delta_does_not_retry_direct_server_errors_as_legacy(tmp_path, status):
    release, plan, _ = _signed_delta(tmp_path, {"DesktopCompanion.exe": b"new"})

    def opener(request, *, timeout):
        assert request.get_method() == "GET"
        assert request.full_url.startswith("https://example.test/api/v1/update/objects/")
        raise HTTPError(request.full_url, status, "object unavailable", {}, None)

    with pytest.raises(HTTPError) as caught:
        update_service.download_delta_update(release, plan, opener=opener)
    assert caught.value.code == status
    assert not plan.staging_dir.exists()


def test_controller_refreshes_release_after_expired_delta(tmp_path, monkeypatch):
    release, plan, _ = _signed_delta(tmp_path, {"DesktopCompanion.exe": b"new"})
    release = replace(release, download_url="https://example.test/old.exe")
    latest = replace(release, version="4.2.0", download_url="https://example.test/new.exe")
    downloads = []
    keys = {"test": public_key_from_seed(bytes(range(32))).hex()}

    def expired_delta(*args, **kwargs):
        raise HTTPError(release.cas_objects_url_template, 404, "expired", {}, None)

    def checked_fetch(server_url, *, public_keys, require_signature):
        assert server_url == "https://example.test"
        assert public_keys == keys and require_signature
        return latest

    def download_installer(selected, directory, **kwargs):
        downloads.append(selected)
        return directory / "new.exe"

    monkeypatch.setattr(update_service, "download_delta_update", expired_delta)
    monkeypatch.setattr(update_service, "fetch_latest_release", checked_fetch)
    controller = update_service.UpdateController(
        server_url="https://example.test", current_version="3.9.2", updates_dir=tmp_path,
        downloader=download_installer, public_keys=keys, require_signature=True,
    )
    try:
        controller._run_download(release, plan, threading.Event())
        assert downloads == [latest]
    finally:
        controller.shutdown()


@pytest.mark.parametrize("scenario", ["missing", "exception", "threshold", "cached", "valid"])
def test_v09_only_a_valid_economical_candidate_reaches_ui(tmp_path, qtbot, monkeypatch, scenario):
    release, plan, _ = _signed_delta(tmp_path, {"DesktopCompanion.exe": b"new"})
    payload = b"verified installer"
    release = replace(release, download_url="https://example.test/setup.exe",
                      sha256=hashlib.sha256(payload).hexdigest(), size_bytes=100)
    if scenario == "missing":
        plan = replace(plan, files_manifest=({"path": "assets/data.bin"},))
    elif scenario == "exception":
        plan = replace(plan, files_manifest=({"path": None},))
    elif scenario == "threshold":
        plan = replace(plan, download_bytes=85)
    elif scenario == "cached":
        (tmp_path / release.filename).write_bytes(payload)
    controller = update_service.UpdateController(
        current_version="3.9.2", install_dir=plan.install_dir, updates_dir=tmp_path,
    )
    monkeypatch.setattr(controller, "_fetch_verified_manifest", lambda: release)
    monkeypatch.setattr(update_service, "fetch_release_files", lambda *a, **kw: plan.files_manifest)
    monkeypatch.setattr(update_service, "compute_delta_plan", lambda *a, **kw: plan)
    try:
        with qtbot.waitSignal(controller._checkFinished) as signal:
            assert controller.check_for_updates()
        qtbot.waitUntil(lambda: controller.snapshot.phase != "checking")
        expected = plan if scenario == "valid" else tmp_path / release.filename if scenario == "cached" else None
        assert signal.args[2] == expected
        assert controller.snapshot.update_mode == ("delta" if scenario == "valid" else "full")
        assert controller.snapshot.phase == ("ready" if scenario == "cached" else "available")
        assert controller._delta_plan is (plan if scenario == "valid" else None)
    finally:
        controller.shutdown()
