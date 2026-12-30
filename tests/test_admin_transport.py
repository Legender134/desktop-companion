"""Admin credentials must stay on a verified TLS session or local SSH tunnel."""
from __future__ import annotations

from unittest.mock import patch
import urllib.request

import pytest

from tools.publish_release import ReleasePublisher


@pytest.mark.parametrize("url", [
    "http://updates.example.test",
    "http://127.0.0.1.example.test",
    "http://localhost:8010",
    "http://127.0.0.1@updates.example.test",
    "http://127.0.0.1:9000@updates.example.test",
    "http://[2001:db8::1]",
    "http://[::1].example.test",
    "https://user:secret@example.test",
    "https://updates.example.test/#fragment",
])
def test_admin_transport_rejects_unsafe_destinations_before_network(url):
    with patch("urllib.request.build_opener") as opener:
        with pytest.raises(ValueError):
            ReleasePublisher(url)
        opener.assert_not_called()


@pytest.mark.parametrize("url", ["http://127.0.0.1:18080", "http://[::1]:18080"])
def test_admin_tunnel_never_inherits_a_system_proxy(monkeypatch, url):
    monkeypatch.setenv("http_proxy", "http://proxy.example.test:9999")
    publisher = ReleasePublisher(url + "/")
    assert publisher.base_url == url
    assert not any(isinstance(handler, urllib.request.ProxyHandler) and handler.proxies
                   for handler in publisher.opener.handlers)


def test_https_admin_origin_keeps_redirects_disabled():
    publisher = ReleasePublisher("https://updates.example.test")
    redirects = [h for h in publisher.opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
    assert len(redirects) == 1
    assert redirects[0].redirect_request(None, None, 302, "", {}, "https://other.example.test") is None


@pytest.mark.parametrize("override", [False, True])
def test_release_and_pet_uploads_share_the_admin_origin(tmp_path, monkeypatch, override):
    from tools import build_pet_store_packs, publish_release

    tunnel = "http://127.0.0.1:14765"
    explicit = "https://releases.example.test"
    monkeypatch.setenv("COMPANION_ADMIN_URL", tunnel)
    monkeypatch.setenv("COMPANION_ADMIN_PASSWORD", "synthetic")
    expected = explicit if override else tunnel
    with patch.object(publish_release, "publish_release") as publish:
        args = ["--dist-dir", str(tmp_path), "--installer-path", "demo.exe", "--version", "1.0.0"]
        if override:
            args.extend(["--server-url", explicit])
        assert publish_release.main(args) == 0
        assert publish.call_args.kwargs["server_url"] == expected
    with (
        patch.object(build_pet_store_packs, "build_catalog", return_value={"pets": []}),
        patch.object(build_pet_store_packs, "_publish") as upload,
    ):
        args = ["--upload", "--output", str(tmp_path)]
        if override:
            args.extend(["--server", explicit])
        assert build_pet_store_packs.main(args) == 0
        assert upload.call_args.args[2] == expected
