"""End-to-end tests for the Hangzhou update & feedback backend server."""

from __future__ import annotations

from base64 import b64decode
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import socket
import sys
import threading
import urllib.error
import urllib.request
import zipfile

import pytest

_SERVER_PARENT = Path(__file__).resolve().parents[1] / "server"
if str(_SERVER_PARENT) not in sys.path:
    sys.path.insert(0, str(_SERVER_PARENT))

from desktop_companion_server import app as server_module
from desktop_companion_server.app import ServerConfig, create_server


@pytest.fixture
def live_http_server(tmp_path: Path):
    config = ServerConfig(
        host="127.0.0.1",
        port=0,
        data_dir=tmp_path / "data",
        admin_password="test-admin-secret-password",
        session_secret="0123456789abcdef" * 4,
        initial_version="3.0.0",
        rate_limit_max=3,
        rate_limit_window_sec=60,
        login_limit_max=2,
        login_limit_window_sec=60,
    )
    server = create_server(config)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def live_server(live_http_server):
    return f"http://127.0.0.1:{live_http_server.server_port}", live_http_server.app.config


def _request(
    url: str,
    *,
    method: str = "GET",
    json_body: dict | None = None,
    raw_body: bytes | None = None,
    headers: dict[str, str] | None = None,
):
    req_headers = dict(headers or {})
    data = raw_body
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers.items()), err.read()


def _login_cookie(base_url: str, password: str = "test-admin-secret-password") -> str:
    status, headers, _ = _request(
        f"{base_url}/admin/login", method="POST", json_body={"password": password}
    )
    assert status == 200
    cookie = headers.get("Set-Cookie", "")
    assert "companion_admin_session=" in cookie
    return cookie.split(";", 1)[0]


def test_health_and_default_latest_manifest(live_server):
    base_url, _ = live_server
    status, _, body = _request(f"{base_url}/health")
    assert status == 200
    assert json.loads(body)["ok"] is True

    status, _, body = _request(f"{base_url}/api/v1/update/latest")
    assert status == 200
    manifest = json.loads(body)
    assert manifest["version"] == "3.0.0"
    assert manifest["download_url"] == ""
    assert manifest["mandatory"] is False


def _wallpaper_test_asset(filename, body, **changes):
    return {
        "id": "songyu-4k",
        "pet_id": "songyu",
        "form_id": None,
        "title": "宋玉原画",
        "filename": filename,
        "mime_type": "image/png",
        "width": 2,
        "height": 3,
        "size_bytes": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
        "is_default": True,
        **changes,
    }


_WALLPAPER_TEST_PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAIAAAADCAIAAAA2iEnWAAAACXBIWXMAAA9hAAAPYQGoP6dpAAAAFElEQVQImWNUMXVjYGBgYmBgQFAAC/8ApW/4/dEAAAAASUVORK5CYII="
)


def test_wallpaper_catalog_publish_integrity_and_legacy_downloads(live_server, live_http_server, monkeypatch):
    base_url, _ = live_server
    public_url = f"{base_url}/api/v1/wallpapers"
    admin_url = f"{base_url}/admin/api/wallpapers/catalog"
    upload_url = f"{base_url}/admin/api/wallpapers/upload"
    download_url = f"{base_url}/downloads/wallpapers"
    status, headers, body = _request(public_url)
    assert status == 200
    assert headers["Cache-Control"] == "no-cache"
    empty = json.loads(body)
    assert empty["schema_version"] == 1
    assert empty["revision"]
    assert empty["wallpapers"] == []
    assert _request(admin_url, method="POST", json_body={"wallpapers": []})[0] == 401

    admin = {"Cookie": _login_cookie(base_url)}
    filename = "wallpaper-v1.png"
    png = _WALLPAPER_TEST_PNG
    assert _request(f"{upload_url}/{filename}", method="PUT", raw_body=b"legacy bytes", headers=admin)[0] == 200
    assert _request(f"{download_url}/{filename}")[2] == b"legacy bytes"
    status, _, body = _request(f"{upload_url}/{filename}", method="PUT", raw_body=png, headers=admin)
    assert status == 200
    asset = _wallpaper_test_asset(filename, png)
    assert json.loads(body)["sha256"] == asset["sha256"]

    def publish(*rows):
        return _request(admin_url, method="POST", json_body={"wallpapers": list(rows)}, headers=admin)

    assert publish({**asset, "filename": "missing.png"})[0] == 400
    assert publish({**asset, "sha256": "0" * 64})[0] == 400
    assert publish({**asset, "width": 3})[0] == 400
    assert publish({**asset, "size_bytes": len(png) + 1})[0] == 400
    assert publish({**asset, "mime_type": "image/jpeg"})[0] == 400
    assert publish({**asset, "filename": "../wallpaper-v1.png"})[0] == 400
    assert publish({key: value for key, value in asset.items() if key != "form_id"})[0] == 400
    assert publish(asset, {**asset, "id": "default-conflict"})[0] == 400
    assert publish(asset, {**asset, "form_id": "new-form"})[0] == 400
    damaged = bytearray(png)
    damaged[damaged.index(b"IDAT") + 4] ^= 1
    bad_file = bytes(damaged)
    assert _request(f"{upload_url}/bad.png", method="PUT", raw_body=bad_file, headers=admin)[0] == 200
    assert publish(_wallpaper_test_asset("bad.png", bad_file))[0] == 400
    assert json.loads(_request(public_url)[2]) == empty

    form_asset = {**asset, "id": "form-wallpaper", "form_id": "new-form"}
    status, _, body = publish(asset, form_asset)
    assert status == 200
    catalog = json.loads(_request(public_url)[2])
    assert catalog == {key: value for key, value in json.loads(body).items() if key != "ok"}
    assert catalog["wallpapers"] == [asset, form_asset]
    assert catalog["revision"] != empty["revision"]
    status, _, body = _request(f"{download_url}/{filename}")
    assert (status, body) == (200, png)
    status, headers, body = _request(f"{download_url}/{filename}", method="HEAD")
    assert (status, body, headers["Content-Length"]) == (200, b"", str(len(png)))
    status, _, body = _request(f"{download_url}/{filename}", headers={"Range": "bytes=0-3"})
    assert (status, body) == (206, png[:4])
    assert _request(f"{upload_url}/{filename}", method="PUT", raw_body=b"replacement", headers=admin)[0] == 400

    def fail_atomic_write(*args):
        raise OSError("injected catalog write failure")

    with monkeypatch.context() as patch:
        patch.setattr(server_module.ReleaseStore, "_atomic_write", staticmethod(fail_atomic_write))
        assert publish()[0] == 500
    assert json.loads(_request(public_url)[2]) == catalog
    assert publish()[0] == 200
    assert json.loads(_request(public_url)[2]) == empty

    store = live_http_server.app.wallpapers
    live_http_server.app.wallpapers = server_module.WallpaperStore(store.wallpapers_dir)
    assert json.loads(_request(public_url)[2]) == empty
    assert _request(f"{upload_url}/{filename}", method="PUT", raw_body=b"replacement", headers=admin)[0] == 400
    assert _request(f"{download_url}/{filename}")[2] == png


def _damage_wallpaper_without_changing_size(path):
    original_info = path.stat()
    original = path.read_bytes()
    damaged = bytes([original[0] ^ 1]) + original[1:]
    path.write_bytes(damaged)
    os.utime(path, ns=(original_info.st_atime_ns, original_info.st_mtime_ns))
    return damaged


def test_verified_wallpaper_snapshot_rechecks_only_changed_files_outside_lock(tmp_path, monkeypatch):
    store = server_module.WallpaperStore(tmp_path)
    png = _WALLPAPER_TEST_PNG
    first, second = (_wallpaper_test_asset(name, png, id=name[:-4], is_default=False)
                     for name in ("first.png", "second.png"))
    for row in (first, second):
        (tmp_path / row["filename"]).write_bytes(png)
    published = store.publish_catalog({"wallpapers": [first, second]})
    hashed = []
    digest = hashlib.file_digest
    def count(stream, *args):
        assert not store._lock.locked()
        hashed.append(Path(stream.name).name)
        return digest(stream, *args)
    monkeypatch.setattr(hashlib, "file_digest", count)
    copy = store.get_catalog()
    copy["wallpapers"].clear()
    assert store.get_catalog() == published
    assert hashed == []
    _damage_wallpaper_without_changing_size(tmp_path / "first.png")
    assert store.get_catalog()["wallpapers"] == [second]
    assert store.get_catalog()["wallpapers"] == [second]
    assert hashed == ["first.png"]


def test_changed_wallpaper_hash_does_not_block_publication_or_revive_old_snapshot(tmp_path, monkeypatch):
    store = server_module.WallpaperStore(tmp_path)
    png = _WALLPAPER_TEST_PNG
    path = tmp_path / "image.png"
    path.write_bytes(png)
    store.publish_catalog({"wallpapers": [_wallpaper_test_asset(path.name, png)]})
    _damage_wallpaper_without_changing_size(path)
    started, resume = threading.Event(), threading.Event()
    digest = hashlib.file_digest
    def slow(stream, *args):
        started.set()
        assert resume.wait(3)
        return digest(stream, *args)
    monkeypatch.setattr(hashlib, "file_digest", slow)
    observed = []
    reader = threading.Thread(target=lambda: observed.append(store.get_catalog()))
    reader.start()
    try:
        assert started.wait(2)
        empty = store.publish_catalog({"wallpapers": []})
        assert store.get_catalog() == empty
    finally:
        resume.set()
        reader.join(3)
    assert observed == [empty]


def test_simultaneous_gets_share_one_changed_file_digest(tmp_path, monkeypatch):
    store = server_module.WallpaperStore(tmp_path)
    path = tmp_path / "shared.png"
    path.write_bytes(_WALLPAPER_TEST_PNG)
    asset = _wallpaper_test_asset(path.name, _WALLPAPER_TEST_PNG)
    store.publish_catalog({"wallpapers": [asset]})
    _damage_wallpaper_without_changing_size(path)
    hashing, waiting, resume = threading.Event(), threading.Event(), threading.Event()
    calls = []
    digest = hashlib.file_digest

    def slow(stream, *args):
        assert not store._lock.locked()
        calls.append(stream.name)
        hashing.set()
        assert resume.wait(3)
        return digest(stream, *args)

    class ObservedFuture(server_module.Future):
        def result(self, *args, **kwargs):
            waiting.set()
            return super().result(*args, **kwargs)

    monkeypatch.setattr(server_module, "Future", ObservedFuture)
    monkeypatch.setattr(hashlib, "file_digest", slow)
    with server_module.ThreadPoolExecutor(max_workers=2) as readers:
        first = readers.submit(store.get_catalog)
        try:
            assert hashing.wait(2)
            second = readers.submit(store.get_catalog)
            assert waiting.wait(2)
        finally:
            resume.set()
        assert first.result()["wallpapers"] == second.result()["wallpapers"] == []
    assert len(calls) == 1


def test_unicode_password_and_malformed_session_signature(live_server, live_http_server):
    from dataclasses import replace
    url, config = live_server
    live_http_server.app.config = replace(config, admin_password="正确🔐")
    assert _request(f"{url}/admin/login", method="POST", json_body={"password": "别的密码"})[0] == 401
    assert _request(f"{url}/admin/login", method="POST", json_body={"password": "正确🔐"})[0] == 200
    assert _request(f"{url}/admin/login", method="POST", json_body={"password": "\ud800"})[0] == 401
    sessions = live_http_server.app.sessions
    stamp, nonce, sig = sessions.issue().split(".")
    assert not sessions.verify(f"{stamp}.{nonce}." + "非" * 64)
    assert not sessions.verify(f"{stamp}.\ud800.{sig}")


def test_wallpaper_catalog_excludes_damaged_or_missing_files_and_recovers(live_server, live_http_server):
    base_url, config = live_server
    data_dir = config.data_dir / "wallpapers"
    public_url = f"{base_url}/api/v1/wallpapers"
    upload_url = f"{base_url}/admin/api/wallpapers/upload"
    admin = {"Cookie": _login_cookie(base_url)}
    png = _WALLPAPER_TEST_PNG
    pet_default = _wallpaper_test_asset("default.png", png)
    form_default = _wallpaper_test_asset("form.png", png, id="form-wallpaper", form_id="new-form")
    for asset in (pet_default, form_default):
        assert _request(
            f"{upload_url}/{asset['filename']}", method="PUT", raw_body=png, headers=admin,
        )[0] == 200
    assert _request(
        f"{base_url}/admin/api/wallpapers/catalog", method="POST",
        json_body={"wallpapers": [pet_default, form_default]}, headers=admin,
    )[0] == 200
    full_catalog = json.loads(_request(public_url)[2])
    assert json.loads(_request(public_url)[2]) == full_catalog

    first_file = data_dir / pet_default["filename"]
    damaged = _damage_wallpaper_without_changing_size(first_file)
    only_form = json.loads(_request(public_url)[2])
    assert only_form["wallpapers"] == [form_default]
    assert only_form["revision"] != full_catalog["revision"]

    second_file = data_dir / form_default["filename"]
    second_file.write_bytes(b"truncated")
    empty = json.loads(_request(public_url)[2])
    assert empty["wallpapers"] == []
    assert empty["revision"] != only_form["revision"]
    second_file.unlink()
    assert json.loads(_request(public_url)[2]) == empty

    live_http_server.app.wallpapers = server_module.WallpaperStore(data_dir)
    assert json.loads(_request(public_url)[2]) == empty
    for asset in (pet_default, form_default):
        url = f"{upload_url}/{asset['filename']}"
        assert _request(url, method="PUT", raw_body=damaged, headers=admin)[0] == 400
        assert _request(url, method="PUT", raw_body=png, headers=admin)[0] == 200
    assert json.loads(_request(public_url)[2]) == full_catalog


def test_wallpaper_catalog_preserves_deployed_songyu_and_explicit_empty(live_server, live_http_server, monkeypatch):
    base_url, config = live_server
    filename = "songyu_wallpaper_4k.png"
    deployed = _WALLPAPER_TEST_PNG
    monkeypatch.setattr(server_module, "_LEGACY_WALLPAPER", _wallpaper_test_asset(filename, deployed))
    legacy_path = config.data_dir / "wallpapers" / filename
    legacy_path.write_bytes(deployed)
    live_http_server.app.wallpapers = server_module.WallpaperStore(config.data_dir / "wallpapers")
    admin = {"Cookie": _login_cookie(base_url)}
    public_url = f"{base_url}/api/v1/wallpapers"
    initial_catalog = json.loads(_request(public_url)[2])
    assert initial_catalog["wallpapers"] == [_wallpaper_test_asset(filename, deployed)]
    _damage_wallpaper_without_changing_size(legacy_path)
    unavailable = json.loads(_request(public_url)[2])
    assert unavailable["wallpapers"] == []
    assert unavailable["revision"] != initial_catalog["revision"]
    legacy_path.write_bytes(deployed)
    assert json.loads(_request(public_url)[2]) == initial_catalog
    assert _request(
        f"{base_url}/admin/api/wallpapers/catalog", method="POST", json_body={"wallpapers": []}, headers=admin,
    )[0] == 200
    assert json.loads(_request(public_url)[2])["wallpapers"] == []
    assert _request(
        f"{base_url}/admin/api/wallpapers/upload/{filename}", method="PUT", raw_body=b"replacement", headers=admin,
    )[0] == 400
    assert _request(f"{base_url}/downloads/wallpapers/{filename}")[2] == deployed


def test_feedback_submission_validation_persistence_and_rate_limit(live_server):
    base_url, _ = live_server

    # Empty content rejected
    status, _, _ = _request(
        f"{base_url}/api/v1/feedback",
        method="POST",
        json_body={"category": "bug", "content": "   "},
    )
    assert status == 400

    # Unknown category rejected
    status, _, _ = _request(
        f"{base_url}/api/v1/feedback",
        method="POST",
        json_body={"category": "invalid", "content": "hello"},
    )
    assert status == 400

    # Valid submission persisted (rate_limit_max=3 total attempts from same IP already used 2 above)
    status, _, body = _request(
        f"{base_url}/api/v1/feedback",
        method="POST",
        json_body={
            "category": "feature",
            "content": "=cmd|' /C calc'!A0 希望增加新灵伴",
            "contact": "user@example.com",
            "app_version": "3.0.0",
            "os_info": "Windows 11",
            "pet_id": "songyu",
            "extra_info": "log line 1\nlog line 2",
        },
    )
    assert status == 201
    created = json.loads(body)
    assert created["ok"] is True
    assert created["id"] == 1

    # 4th attempt hits rate limit
    status, _, _ = _request(
        f"{base_url}/api/v1/feedback",
        method="POST",
        json_body={"category": "other", "content": "too fast"},
    )
    assert status == 429

    # Verify via authenticated admin API
    cookie = _login_cookie(base_url)
    status, _, body = _request(f"{base_url}/admin/api/feedback", headers={"Cookie": cookie})
    assert status == 200
    listing = json.loads(body)
    assert listing["total"] == 1
    assert listing["counts"]["new"] == 1
    item = listing["items"][0]
    assert item["category"] == "feature"
    assert item["pet_id"] == "songyu"
    assert item["contact"] == "user@example.com"

    # Update status and admin note
    status, _, body = _request(
        f"{base_url}/admin/api/feedback/1",
        method="PATCH",
        headers={"Cookie": cookie},
        json_body={"status": "resolved", "admin_note": "已安排在 3.1.0"},
    )
    assert status == 200
    updated = json.loads(body)["item"]
    assert updated["status"] == "resolved"
    assert updated["admin_note"] == "已安排在 3.1.0"

    # CSV export neutralizes formula injection
    status, _, csv_body = _request(f"{base_url}/admin/api/feedback.csv", headers={"Cookie": cookie})
    assert status == 200
    csv_text = csv_body.decode("utf-8-sig")
    assert "'=cmd|" in csv_text


def test_admin_auth_and_login_throttle(live_server):
    base_url, _ = live_server
    # Unauthenticated admin API rejected
    status, _, _ = _request(f"{base_url}/admin/api/feedback")
    assert status == 401

    # Wrong password twice -> 3rd attempt blocked (login_limit_max=2)
    for _ in range(2):
        status, _, _ = _request(
            f"{base_url}/admin/login", method="POST", json_body={"password": "wrong"}
        )
        assert status == 401
    status, _, _ = _request(
        f"{base_url}/admin/login", method="POST", json_body={"password": "test-admin-secret-password"}
    )
    assert status == 429


def test_release_upload_publish_download_and_range(live_server, live_http_server, monkeypatch):
    base_url, _ = live_server
    cookie = _login_cookie(base_url)
    payload = b"MZ-fake-installer-binary-" + (b"0123456789" * 1000)
    expected_sha = hashlib.sha256(payload).hexdigest()

    # Path traversal rejected
    status, _, _ = _request(
        f"{base_url}/admin/api/release/upload/..%2Fevil.exe",
        method="PUT",
        headers={"Cookie": cookie},
        raw_body=payload,
    )
    assert status == 400

    # Valid upload
    status, _, body = _request(
        f"{base_url}/admin/api/release/upload/DesktopCompanion-Setup-3.1.0.exe",
        method="PUT",
        headers={"Cookie": cookie},
        raw_body=payload,
    )
    assert status == 200
    uploaded = json.loads(body)
    assert uploaded["sha256"] == expected_sha
    assert uploaded["size_bytes"] == len(payload)

    # Publish metadata
    status, _, body = _request(
        f"{base_url}/admin/api/release/metadata",
        method="POST",
        headers={"Cookie": cookie},
        json_body={
            "version": "3.1.0",
            "filename": "DesktopCompanion-Setup-3.1.0.exe",
            "notes": "- 新增自动检测更新\n- 新增问题反馈",
            "mandatory": False,
        },
    )
    assert status == 200
    published = json.loads(body)["manifest"]
    assert published["version"] == "3.1.0"
    assert published["sha256"] == expected_sha
    assert published["download_url"].endswith("/downloads/DesktopCompanion-Setup-3.1.0.exe")

    # Public latest manifest reflects release
    status, _, body = _request(f"{base_url}/api/v1/update/latest")
    assert status == 200
    latest = json.loads(body)
    assert latest["version"] == "3.1.0"
    assert latest["sha256"] == expected_sha

    # Full download matches bytes
    status, headers, downloaded = _request(latest["download_url"])
    assert status == 200
    assert downloaded == payload
    assert int(headers["Content-Length"]) == len(payload)

    # Partial Range download
    status, headers, partial = _request(latest["download_url"], headers={"Range": "bytes=0-15"})
    assert status == 206
    assert partial == payload[:16]
    assert headers["Content-Range"] == f"bytes 0-15/{len(payload)}"

    for invalid_range in ("bytes=-", "bytes=12-1", "bytes=0-" + "9" * 4500):
        status, headers, body = _request(latest["download_url"], headers={"Range": invalid_range})
        assert (status, headers["Content-Range"], body) == (416, f"bytes */{len(payload)}", b"")

    # An upload using the active installer name cannot replace its bytes.
    payload_v2 = b"MZ-installer-v3.2.0-binary"
    first_filename = latest["filename"]
    status, _, _ = _request(
        f"{base_url}/admin/api/release/upload/{first_filename}",
        method="PUT",
        headers={"Cookie": cookie},
        raw_body=payload_v2,
    )
    assert status == 200
    assert _request(latest["download_url"])[2] == payload
    status, _, _ = _request(
        f"{base_url}/admin/api/release/metadata",
        method="POST",
        headers={"Cookie": cookie},
        json_body={"version": "3.2.0", "filename": first_filename},
    )
    assert status == 400
    assert _request(latest["download_url"])[2] == payload
    second_filename = "DesktopCompanion-Setup-3.2.0.exe"
    assert _request(
        f"{base_url}/admin/api/release/upload/{second_filename}",
        method="PUT", headers={"Cookie": cookie}, raw_body=payload_v2,
    )[0] == 200
    metadata_url = f"{base_url}/admin/api/release/metadata"
    metadata = {"version": "3.2.0", "filename": second_filename, "notes": "- v3.2.0"}
    for malformed in ([], {}, True, float("nan"), float("inf")):
        assert _request(metadata_url, method="POST", headers={"Cookie": cookie},
                        json_body={**metadata, "size_bytes": malformed})[0] == 400
    store = live_http_server.app.releases
    original_write = store._atomic_write

    def fail_latest_switch(path, body):
        if path == store.manifest_path:
            raise OSError("simulated rename failure")
        original_write(path, body)

    with monkeypatch.context() as failed:
        failed.setattr(store, "_atomic_write", fail_latest_switch)
        assert _request(metadata_url, method="POST", headers={"Cookie": cookie}, json_body=metadata)[0] == 500
    assert _request(f"{base_url}/downloads/{second_filename}")[0] == 404
    assert json.loads(_request(f"{base_url}/api/v1/update/latest")[2]) == latest
    assert _request(latest["download_url"])[2] == payload
    status, _, body = _request(
        metadata_url,
        method="POST",
        headers={"Cookie": cookie},
        json_body=metadata,
    )
    assert status == 200
    second = json.loads(body)["manifest"]
    assert second["filename"] != first_filename
    assert _request(second["download_url"])[2] == payload_v2
    assert _request(latest["download_url"])[2] == payload
    status, _, body = _request(f"{base_url}/admin/api/release", headers={"Cookie": cookie})
    assert status == 200
    files = [entry["filename"] for entry in json.loads(body)["files"]]
    assert set(files) == {first_filename, second["filename"]}
    assert _request(
        f"{base_url}/admin/api/release/metadata", method="POST", headers={"Cookie": cookie},
        json_body={"version": "3.3.0"},
    )[0] == 200
    assert _request(latest["download_url"])[0] == 404
    assert _request(second["download_url"])[2] == payload_v2


def test_release_cas_publication_and_grace_period_gc(live_server, live_http_server, monkeypatch):
    base, config = live_server
    headers = {"Cookie": _login_cookie(base)}
    admin = f"{base}/admin/api/release"
    update = f"{base}/api/v1/update"
    store = live_http_server.app.releases
    first = b"old program"
    next_program = b"new program"
    unchanged = b"unchanged library"
    old_sha, new_sha, unchanged_sha = (
        hashlib.sha256(item).hexdigest() for item in (first, next_program, unchanged)
    )

    def upload(digest, payload, expected=200):
        assert _request(f"{admin}/object/{digest}", method="PUT", raw_body=payload, headers=headers)[0] == expected

    def latest():
        return json.loads(_request(f"{update}/latest")[2])

    def post(url, data, admin_headers=headers):
        return _request(url, method="POST", json_body=data, headers=admin_headers)

    assert latest()["delta_available"] is False
    assert latest()["cas_objects_available"] is False
    assert _request(f"{update}/files")[0] == 404
    assert post(f"{admin}/objects/check", {"hashes": [old_sha]}, {})[0] == 401
    assert _request(f"{admin}/object/{old_sha}", method="PUT", raw_body=first)[0] == 401
    assert post(f"{admin}/files", {}, {})[0] == 401
    status, _, body = post(f"{admin}/objects/check", {"hashes": [old_sha, old_sha.upper(), unchanged_sha]})
    assert status == 200
    assert json.loads(body)["missing"] == [old_sha, unchanged_sha]
    upload(old_sha, b"incorrect bytes", expected=400)
    objects_dir = config.data_dir / "releases" / "cas" / "objects"
    assert not [path for path in objects_dir.rglob("*") if path.is_file()]
    upload(old_sha, first)
    upload(unchanged_sha, unchanged)
    empty_sha = hashlib.sha256(b"").hexdigest()
    upload(empty_sha, b"")

    library = {"path": "_internal/共享.dll", "sha256": unchanged_sha, "size": len(unchanged)}
    executable = {"path": "DesktopCompanion.exe", "sha256": old_sha, "size": len(first)}
    for name in ("../x.dll", "C:/x.dll", "_internal\\x.dll", "/x.dll", "unins000.dat", ".installed-manifest.json"):
        assert post(f"{admin}/files", {"version": "3.1", "files": [dict(executable, path=name)]})[0] == 400
    assert post(f"{admin}/files", {"version": "3.1", "files": [dict(executable, sha256=new_sha)]})[0] == 400
    assert post(f"{admin}/files", {"version": "3.1", "files": [dict(executable, size=0)]})[0] == 400
    assert post(f"{admin}/files", {"version": "3.1", "files": [executable, dict(executable, path="desktopcompanion.EXE")]})[0] == 400
    assert post(f"{admin}/files", {"version": "3.1", "files": [executable, library]})[0] == 200
    assert latest()["delta_available"] is False
    assert latest()["cas_objects_available"] is False
    assert _request(f"{update}/objects/{old_sha}")[0] == 404
    assert post(f"{admin}/metadata", {"version": "3.1"})[0] == 200
    manifest = latest()
    assert manifest["delta_available"] is False
    assert manifest["cas_objects_available"] is True
    assert manifest["files_manifest_url"] == "/api/v1/update/files"
    assert manifest["cas_objects_url_template"] == "/api/v1/update/objects/{sha256}"
    status, _, body = _request(f"{update}/files")
    assert status == 200
    assert json.loads(body) == {"version": "3.1", "files": [executable, library], "total_bytes": len(first + unchanged)}
    files_bytes = body
    assert (objects_dir / old_sha[:2] / old_sha).read_bytes() == first
    object_url = f"{update}/objects/{old_sha}"
    for method in ("GET", "HEAD"):
        status, object_headers, body = _request(object_url, method=method)
        assert (status, body) == (200, first if method == "GET" else b"")
        assert object_headers["Cache-Control"] == "public, max-age=31536000, immutable"
        assert object_headers["ETag"] == f'"{old_sha}"'
        assert object_headers["Accept-Ranges"] == "bytes"
    status, object_headers, body = _request(object_url, headers={"Range": "bytes=-3"})
    assert (status, body) == (206, first[-3:])
    assert object_headers["Content-Range"] == f"bytes {len(first) - 3}-{len(first) - 1}/{len(first)}"
    assert object_headers["ETag"] == f'"{old_sha}"'
    assert _request(object_url + ";extra")[0] == 404
    for digest in (new_sha, empty_sha, old_sha.upper(), "junk", f"{old_sha}/extra"):
        assert _request(f"{update}/objects/{digest}")[0] == 404

    observed = {}
    def lock_is_free():
        lock = store._lock
        acquired = []
        def check():
            if lock.acquire(timeout=1):
                acquired.append(True)
                lock.release()
        thread = threading.Thread(target=check)
        thread.start()
        thread.join(2)
        return bool(acquired)

    serve_file = server_module.CompanionRequestHandler._serve_file
    def checked_serve(handler, *args, **kwargs):
        observed["network"] = lock_is_free()
        return serve_file(handler, *args, **kwargs)

    monkeypatch.setattr(server_module.CompanionRequestHandler, "_serve_file", checked_serve)
    assert _request(object_url)[2] == first
    assert _request(f"{base}/downloads/objects/{old_sha}", method="HEAD")[0] == 200
    assert observed["network"]

    upload(new_sha, next_program)
    executable.update(sha256=new_sha, size=len(next_program))
    assert post(f"{admin}/files", {"version": "3.2", "files": [executable, library]})[0] == 200
    assert post(f"{admin}/metadata", {"version": "3.2", "files_manifest_sha256": "f" * 64})[0] == 400
    with monkeypatch.context() as bounded:
        def unexpected_stat(*_args, **_kwargs):
            raise AssertionError("cached update metadata touched the CAS")

        bounded.setattr(store, "_object_present", unexpected_stat)
        assert latest() == manifest
        assert _request(f"{update}/files")[2] == files_bytes
    assert _request(f"{update}/objects/{new_sha}")[0] == 404
    assert post(f"{admin}/metadata", {"version": "3.2"})[0] == 200
    assert _request(object_url)[2] == first
    restarted = server_module.ReleaseStore(store.releases_dir)
    with restarted.open_object(old_sha) as handle:
        assert handle.read() == first
    assert post(f"{admin}/metadata", {"version": "3.3"})[0] == 200
    assert _request(object_url)[0] == 404
    assert _request(f"{update}/objects/{new_sha}")[2] == next_program
    assert not (objects_dir / old_sha[:2] / old_sha).exists()


def test_legacy_delta_returns_gone_without_reading_the_request_body(live_http_server, monkeypatch):

    def unexpected_read(*_args, **_kwargs):
        pytest.fail("Retired endpoint must not read the request body")

    monkeypatch.setattr(server_module.CompanionRequestHandler, "_read_json_body", unexpected_read)
    connection = http.client.HTTPConnection("127.0.0.1", live_http_server.server_port, timeout=5)
    try:
        # Send headers only. A handler that waits for the promised bytes cannot return 410.
        connection.request("POST", "/api/v1/update/delta", headers={"Content-Length": "4096"})
        with connection.getresponse() as response:
            assert response.status == 410
            assert response.getheader("Connection") == "close"
            assert json.loads(response.read()) == {
                "error": "legacy_delta_retired",
                "message": (
                    "Dynamic delta ZIP endpoint is retired; download the full installer "
                    "or use /api/v1/update/objects/<sha256>."
                ),
            }
    finally:
        connection.close()


def test_latest_cas_availability_tracks_a_missing_and_restored_object(live_server, live_http_server):
    base, _ = live_server
    store = live_http_server.app.releases
    body = b"object"
    digest = hashlib.sha256(body).hexdigest()
    store.save_object(digest, io.BytesIO(body), len(body), 1024)
    store.save_files({"version": "3.1", "files": [{"path": "object.bin", "sha256": digest, "size": len(body)}]})
    assert store.save_metadata({"version": "3.1"}, base)["cas_objects_available"] is True

    store.resolve_object(digest).unlink()
    restarted = server_module.ReleaseStore(store.releases_dir)
    assert restarted.get_manifest(base)["cas_objects_available"] is False
    assert _request(f"{base}/api/v1/update/objects/{digest}")[0] == 404
    assert json.loads(_request(f"{base}/api/v1/update/latest")[2])["cas_objects_available"] is False

    store.save_object(digest, io.BytesIO(body), len(body), 1024)
    assert json.loads(_request(f"{base}/api/v1/update/latest")[2])["cas_objects_available"] is True


def test_request_pool_rejects_overload(live_server, live_http_server):
    base, _ = live_server
    slots = live_http_server._request_slots
    count = server_module.HTTP_WORKERS + server_module.HTTP_PENDING_REQUESTS
    for _ in range(count):
        assert slots.acquire(blocking=False)
    try:
        # The saturated pool rejects at accept time, before reading an HTTP request.
        with socket.create_connection(live_http_server.server_address, timeout=5) as sock:
            with http.client.HTTPResponse(sock) as response:
                response.begin()
                assert (response.status, response.getheader("Retry-After"), response.read()) == (503, "1", b"")
    finally:
        for _ in range(count):
            slots.release()
    assert _request(f"{base}/health")[0] == 200


def test_publish_release_cli_reuses_objects_and_keeps_previous_release(live_server, tmp_path, capsys):
    from tools.publish_release import main

    base, config = live_server
    dist = tmp_path / "dist"
    dist.mkdir()
    installer = tmp_path / "桌面灵伴安装程序.exe"
    exe = dist / "DesktopCompanion.exe"
    library = dist / "static.dll"
    library.write_bytes(b"same version")

    def publish(version, payload):
        exe.write_bytes(payload)
        installer.write_bytes(b"MZ installer " + payload)
        assert main([
            "--server-url", base, "--dist-dir", str(dist), "--installer-path", str(installer),
            "--version", version, "--notes", "更新说明", "--password", config.admin_password,
        ]) == 0

    publish("3.1.0", b"first")
    assert "2/2 objects uploaded" in capsys.readouterr().out
    publish("3.2.0", b"second")
    assert "1/2 objects uploaded" in capsys.readouterr().out
    releases = config.data_dir / "releases"
    assert len(list(releases.glob("*.exe"))) == 2
    assert len([path for path in (releases / "cas" / "objects").glob("*/*") if path.is_file()]) == 3


@pytest.mark.parametrize(("name", "identity", "field"), [
    ("hd-packs", {"pet_id": "sample"}, "pixel_ratio"),
    ("addon-packs", {"pet_id": "sample", "addon_id": "testing"}, "action_count"),
    ("music-packs", {"pack_id": "sample"}, "track_count"),
])
def test_legacy_pack_upsert_preserves_healthy_and_pending_archives(live_server, name, identity, field):
    base, _ = live_server
    headers = {"Cookie": _login_cookie(base)}
    admin = f"{base}/admin/api/{name}"
    public = f"{base}/downloads/{name}"

    def upload(filename, payload):
        return _request(f"{admin}/upload/{filename}", method="PUT", raw_body=payload, headers=headers)

    def upsert(**fields):
        return _request(
            f"{admin}/upsert", method="POST", json_body={**identity, **fields}, headers=headers,
        )

    def archive_bytes(label):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("payload.txt", label)
        return stream.getvalue()

    healthy, pending, replacement = map(archive_bytes, ("healthy", "pending", "replacement"))
    assert upload("healthy.zip", healthy)[0] == 200
    assert _request(f"{public}/healthy.zip")[0] == 404
    assert upsert(filename="healthy.zip")[0] == 200
    assert upload("other.zip", pending)[0] == 200
    assert upsert(filename="missing.zip")[0] == 400
    for malformed in ([], {}, False, float("nan"), float("inf")):
        assert upsert(filename="healthy.zip", **{field: malformed})[0] == 400
    assert _request(f"{public}/healthy.zip")[2] == healthy

    assert upload("healthy.zip", replacement)[0] == 200
    assert _request(f"{public}/healthy.zip")[2] == healthy
    assert upsert(filename="healthy.zip")[0] == 200
    assert _request(f"{public}/healthy.zip")[2] == replacement
    assert _request(f"{public}/other.zip")[0] == 404
    assert upsert(filename="other.zip")[0] == 200
    assert _request(f"{public}/other.zip")[2] == pending
    assert _request(f"{public}/healthy.zip")[0] == 404


def test_pet_store_delete_one_tier(live_server, live_http_server):
    base, _ = live_server
    app = live_http_server.app
    store = app.pet_store
    for filename in ("standard.zip", "hd.zip"):
        store.save_upload_stream(filename, io.BytesIO(b"pet pack"), 8, 1024, preview=False)
    app.hd_packs.save_upload_stream("legacy.zip", io.BytesIO(b"legacy"), 6, 1024)
    app.hd_packs.upsert_pack({"pet_id": "sample", "filename": "legacy.zip"}, base)
    pet = {"pet_id": "sample", "variants": {
        "standard": {"filename": "standard.zip"},
        "hd": {"filename": "hd.zip"},
    }}
    store.upsert_pet(pet, base)
    store.upsert_pet({"pet_id": "sample", "variants": {"standard": {"filename": "standard.zip"}}}, base)
    assert set(store.get_catalog(base)[0]["variants"]) == {"standard", "hd"}
    status, _, body = _request(
        f"{base}/admin/api/pet-store/sample/hd", method="DELETE",
        headers={"Cookie": _login_cookie(base)},
    )
    assert status == 200
    assert set(json.loads(body)["pets"][0]["variants"]) == {"standard"}
    assert set(store.get_catalog(base)[0]["variants"]) == {"standard"}
    assert _request(f"{base}/downloads/pet-store/hd.zip")[0] == 404
    assert _request(f"{base}/downloads/pet-store/standard.zip")[2] == b"pet pack"
    assert _request(f"{base}/downloads/hd-packs/legacy.zip")[2] == b"legacy"

def test_admin_origin_proxy_and_cookie_policy(live_server):
    base, _ = live_server
    url = base + "/admin/login"
    for headers in ({"Origin": "https://example.org"}, {"Sec-Fetch-Site": "cross-site"}):
        assert _request(url, method="POST", headers=headers)[0] == 403
    for proto, secure in (("https", True), ("http", False)):
        status, headers, _ = _request(url, method="POST", headers={"X-Forwarded-Proto": proto},
                                     json_body={"password": "test-admin-secret-password"})
        assert status == 200 and ("; Secure" in headers["Set-Cookie"]) == secure


def test_public_base_url_rejects_invalid_host_and_prefers_configuration(monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    handler = object.__new__(server_module.CompanionRequestHandler)
    config = ServerConfig()
    handler.server = SimpleNamespace(app=SimpleNamespace(config=config), server_port=8080)
    handler.client_address = ("127.0.0.1", 1234)
    for host in ("updates.example.test:443", "localhost", "[::1]:80"):
        handler.headers = {"Host": host, "X-Forwarded-Proto": "https"}
        assert handler._public_base_url() == f"https://{host}"
    for host in ("remote@localhost", "a/b", "example.test:65536", "bad..test",
                 "example.test?x", "example.test#x", "bad\r\nheader", "[::z]"):
        handler.headers = {"Host": host}
        assert handler._public_base_url() == "http://127.0.0.1:8080"
    monkeypatch.setattr(handler.server.app, "config", replace(config, public_base_url="https://updates.example.test"))
    assert handler._public_base_url() == "https://updates.example.test"


def test_untrusted_forwarding_and_bounded_limiter(monkeypatch):
    from types import SimpleNamespace
    from desktop_companion_server import app as server

    handler = object.__new__(server.CompanionRequestHandler)
    handler.server = SimpleNamespace(app=SimpleNamespace(config=ServerConfig()))
    handler.client_address = ("192.0.2.10", 1234)
    handler.headers = {"Host": "localhost", "X-Forwarded-Proto": "https", "X-Forwarded-For": "192.0.2.1"}
    assert handler._public_base_url() == "http://localhost" and handler._client_ip() == "192.0.2.10"
    assert handler.timeout == 30 and ServerConfig().max_upload_mb == 8192
    assert not server.SessionManager("test").verify("².nonce." + "0" * 64)
    clock = [1.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: clock[0])
    limiter = server.SlidingWindowLimiter(1, 10)
    for i in range(12):
        assert limiter.allow(str(i))
    clock[0] += 11
    assert limiter.allow("fresh") and list(limiter._buckets) == ["fresh"]
