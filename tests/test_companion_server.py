"""End-to-end tests for the Hangzhou update & feedback backend server."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sys
import threading
import urllib.error
import urllib.request
import zipfile

import pytest

_SERVER_PARENT = Path(__file__).resolve().parents[1] / "server"
if str(_SERVER_PARENT) not in sys.path:
    sys.path.insert(0, str(_SERVER_PARENT))

from desktop_companion_server.app import ServerConfig, create_server


@pytest.fixture
def live_server(tmp_path: Path):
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
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", config
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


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


def test_release_upload_publish_download_and_range(live_server):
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

    # Publishing a newer release prunes older installer binaries so server keeps ONLY latest
    payload_v2 = b"MZ-installer-v3.2.0-binary"
    status, _, _ = _request(
        f"{base_url}/admin/api/release/upload/DesktopCompanion-Setup-3.2.0.exe",
        method="PUT",
        headers={"Cookie": cookie},
        raw_body=payload_v2,
    )
    assert status == 200
    status, _, _ = _request(
        f"{base_url}/admin/api/release/metadata",
        method="POST",
        headers={"Cookie": cookie},
        json_body={
            "version": "3.2.0",
            "filename": "DesktopCompanion-Setup-3.2.0.exe",
            "notes": "- v3.2.0",
        },
    )
    assert status == 200
    status, _, body = _request(f"{base_url}/admin/api/release", headers={"Cookie": cookie})
    assert status == 200
    files = [entry["filename"] for entry in json.loads(body)["files"]]
    assert files == ["DesktopCompanion-Setup-3.2.0.exe"]
    # Old file is gone
    status, _, _ = _request(f"{base_url}/downloads/DesktopCompanion-Setup-3.1.0.exe")
    assert status == 404


def test_release_delta_publication_and_single_version_gc(live_server, monkeypatch):
    base, config = live_server
    headers = {"Cookie": _login_cookie(base)}
    admin = f"{base}/admin/api/release"
    update = f"{base}/api/v1/update"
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
    assert _request(f"{update}/files")[0] == 404
    assert post(f"{admin}/objects/check", {"hashes": [old_sha]}, {})[0] == 401
    assert _request(f"{admin}/object/{old_sha}", method="PUT", raw_body=first)[0] == 401
    assert post(f"{admin}/files", {}, {})[0] == 401
    status, _, body = post(f"{admin}/objects/check", {"hashes": [old_sha, old_sha.upper(), unchanged_sha]})
    assert status == 200
    assert json.loads(body)["missing"] == [old_sha, unchanged_sha]
    upload(old_sha, b"incorrect bytes", expected=400)
    objects_dir = config.data_dir / "releases" / "objects"
    assert not list(objects_dir.iterdir())
    upload(old_sha, first)
    upload(unchanged_sha, unchanged)
    empty_sha = hashlib.sha256(b"").hexdigest()
    upload(empty_sha, b"")

    library = {"path": "_internal/共享.dll", "sha256": unchanged_sha, "size": len(unchanged)}
    executable = {"path": "DesktopCompanion.exe", "sha256": old_sha, "size": len(first)}
    for name in ("../x.dll", "C:/x.dll", "_internal\\x.dll", "/x.dll", "unins000.dat"):
        assert post(f"{admin}/files", {"version": "3.1", "files": [dict(executable, path=name)]})[0] == 400
    assert post(f"{admin}/files", {"version": "3.1", "files": [dict(executable, sha256=new_sha)]})[0] == 400
    assert post(f"{admin}/files", {"version": "3.1", "files": [dict(executable, size=0)]})[0] == 400
    assert post(f"{admin}/files", {"version": "3.1", "files": [executable, dict(executable, path="desktopcompanion.EXE")]})[0] == 400
    assert post(f"{admin}/files", {"version": "3.1", "files": [executable, library]})[0] == 200
    assert latest()["delta_available"] is False
    assert post(f"{admin}/metadata", {"version": "3.1"})[0] == 200
    manifest = latest()
    assert manifest["delta_available"] is True
    assert manifest["files_manifest_url"] == "/api/v1/update/files"
    assert manifest["delta_url"] == "/api/v1/update/delta"
    status, _, body = _request(f"{update}/files")
    assert status == 200
    assert json.loads(body) == {"version": "3.1", "files": [executable, library], "total_bytes": len(first + unchanged)}
    from desktop_companion_server.app import CompanionRequestHandler, ReleaseStore

    observed = {}
    current_files = ReleaseStore.current_files
    def capture_store(store):
        observed["store"] = store
        return current_files(store)

    def lock_is_free():
        lock = observed["store"]._lock
        acquired = []
        def check():
            if lock.acquire(timeout=1):
                acquired.append(True)
                lock.release()
        thread = threading.Thread(target=check)
        thread.start()
        thread.join(2)
        return bool(acquired)

    write_member = zipfile.ZipFile.write
    def checked_write(archive, *args, **kwargs):
        observed["compression"] = lock_is_free()
        return write_member(archive, *args, **kwargs)

    serve_file = CompanionRequestHandler._serve_file
    def checked_serve(handler, *args):
        observed["network"] = lock_is_free()
        return serve_file(handler, *args)

    monkeypatch.setattr(ReleaseStore, "current_files", capture_store)
    monkeypatch.setattr(zipfile.ZipFile, "write", checked_write)
    monkeypatch.setattr(CompanionRequestHandler, "_serve_file", checked_serve)
    status, zip_headers, archive = post(f"{update}/delta", {"hashes": [old_sha, old_sha, unchanged_sha]}, {})
    assert status == 200
    assert zip_headers["Content-Type"] == "application/zip"
    assert int(zip_headers["Content-Length"]) == len(archive)
    with zipfile.ZipFile(io.BytesIO(archive)) as patch:
        assert patch.namelist() == [old_sha, unchanged_sha]
        assert patch.read(old_sha) == first
        assert patch.read(unchanged_sha) == unchanged
    assert post(f"{update}/delta", {"hashes": [old_sha] * 2001}, {})[0] in {400, 413}
    assert post(f"{update}/delta", {"hashes": ["invalid"]}, {})[0] == 400
    assert post(f"{update}/delta", {"hashes": [new_sha]}, {})[0] == 409
    assert _request(f"{base}/downloads/objects/{old_sha}", method="HEAD")[0] == 200

    assert observed["compression"] and observed["network"]

    upload(new_sha, next_program)
    executable.update(sha256=new_sha, size=len(next_program))
    assert post(f"{admin}/files", {"version": "3.2", "files": [executable, library]})[0] == 200
    assert sorted(p.name for p in objects_dir.iterdir()) == sorted([new_sha, unchanged_sha])
    assert post(f"{admin}/metadata", {"version": "3.2"})[0] == 200
    assert post(f"{update}/delta", {"version": "3.1", "hashes": [unchanged_sha]}, {})[0] == 409
    assert post(f"{update}/delta", {"hashes": [old_sha]}, {})[0] == 409
    assert _request(f"{base}/downloads/objects/{old_sha}")[0] == 404
    (objects_dir / unchanged_sha).unlink()
    assert latest()["delta_available"] is False


def test_publish_release_cli_reuses_objects_and_prunes_previous_release(live_server, tmp_path, capsys):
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
    assert len(list(releases.glob("*.exe"))) == 1
    assert len(list((releases / "objects").iterdir())) == 2

def test_admin_origin_proxy_and_cookie_policy(live_server):
    base, _ = live_server
    url = base + "/admin/login"
    for headers in ({"Origin": "https://example.org"}, {"Sec-Fetch-Site": "cross-site"}):
        assert _request(url, method="POST", headers=headers, json_body={})[0] == 403
    for proto, secure in (("https", True), ("http", False)):
        status, headers, _ = _request(url, method="POST", headers={"X-Forwarded-Proto": proto},
                                     json_body={"password": "test-admin-secret-password"})
        assert status == 200 and ("; Secure" in headers["Set-Cookie"]) == secure


def test_untrusted_forwarding_and_bounded_limiter(monkeypatch):
    from types import SimpleNamespace
    from desktop_companion_server import app as server

    handler = object.__new__(server.CompanionRequestHandler)
    handler.server = SimpleNamespace(app=SimpleNamespace(config=ServerConfig()))
    handler.client_address = ("192.0.2.10", 1234)
    handler.headers = {"Host": "localhost", "X-Forwarded-Proto": "https", "X-Forwarded-For": "192.0.2.1"}
    assert handler._public_base_url() == "http://localhost" and handler._client_ip() == "192.0.2.10"
    assert handler.timeout == 30 and ServerConfig().max_upload_mb == 1536
    assert not server.SessionManager("test").verify("².nonce." + "0" * 64)
    clock = [1.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: clock[0])
    limiter = server.SlidingWindowLimiter(1, 10)
    for i in range(12):
        assert limiter.allow(str(i))
    clock[0] += 11
    assert limiter.allow("fresh") and list(limiter._buckets) == ["fresh"]
