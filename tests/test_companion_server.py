"""End-to-end tests for the Hangzhou update & feedback backend server."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import threading
import urllib.error
import urllib.request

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
