from contextlib import contextmanager
from dataclasses import replace
from email.message import Message
import hashlib
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import io
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import HTTPHandler, HTTPSHandler, ProxyHandler, Request, build_opener
from urllib.response import addinfourl
import zipfile

import pytest

from desktop_companion_server import app as server
from shiyi_desktop_pet import _pack_archive_io as archives, hd_pack_service as hd, modular_pack_service as modular
from shiyi_desktop_pet._catalog_signing import sign_pack_catalog
from shiyi_desktop_pet._release_signing import public_key_from_seed
from shiyi_desktop_pet.feedback_service import submit_feedback
from shiyi_desktop_pet.large_install_gate import InstallRequest, confirm_install_request
from shiyi_desktop_pet.pet_store_service import download_and_install_store_pack, fetch_pet_store_catalog
from shiyi_desktop_pet.product import DEFAULT_SERVER_URL

from test_companion_server import _request, live_http_server, live_server
from test_large_install_gate import _catalog, _choose_button, application


_KEY_ID = "catalog-fixture"
_SEED = bytes(range(32))
_KEYS = {_KEY_ID: public_key_from_seed(_SEED).hex()}
_SHA = "a" * 64


def _addon(**overrides):
    return {
        "pet_id": "shiyi", "addon_id": "wide", "size_bytes": 123,
        "expanded_size_bytes": 456, "sha256": _SHA,
        "download_url": "/downloads/addon-packs/wide.zip", **overrides,
    }


def _wire_response(url, status, raw=b"", **headers):
    wire_headers = Message()
    for key, value in headers.items():
        wire_headers[key] = value
    response = addinfourl(io.BytesIO(raw), wire_headers, url=url, code=status)
    response.msg = f"HTTP {status}"
    return response


@pytest.mark.parametrize("redirect_code", [301, 302, 303, 307, 308])
def test_open_http_rechecks_scheme_at_every_hop(monkeypatch, redirect_code):
    visited = []

    def route(request):
        url = request.full_url
        visited.append(url)
        if url == DEFAULT_SERVER_URL + "/pack":
            return _wire_response(url, 302, Location="https://cdn.example/first")
        if url == "https://cdn.example/first":
            return _wire_response(url, 302, Location="/final")
        if url == "https://cdn.example/final":
            return _wire_response(url, redirect_code, Location=DEFAULT_SERVER_URL + "/clear")
        pytest.fail(f"unexpected network request to {url}")

    class HTTP(HTTPHandler):
        http_open = lambda self, request: route(request)

    class HTTPS(HTTPSHandler):
        https_open = lambda self, request: route(request)

    monkeypatch.setattr(
        archives, "build_opener",
        lambda *handlers: build_opener(ProxyHandler({}), HTTP(), HTTPS(), *handlers),
    )
    with pytest.raises(URLError, match="HTTPS.*HTTP"):
        archives.open_http(Request(DEFAULT_SERVER_URL + "/pack"), timeout=1)
    assert visited == [DEFAULT_SERVER_URL + "/pack", "https://cdn.example/first", "https://cdn.example/final"]


@contextmanager
def _redirect_feedback_server(destination, code):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, json.loads(body)))
            if self.path == "/api/v1/feedback":
                self.send_response(code)
                self.send_header("Location", destination)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            raw = b'{"ok": true, "id": 1}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        worker = threading.Thread(target=http.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}", received
        finally:
            http.shutdown()
            worker.join(timeout=5)


@pytest.mark.parametrize("redirect_code", [302, 307, 308])
def test_feedback_does_not_send_a_body_or_request_to_another_origin(redirect_code):
    with _redirect_feedback_server("/", 307) as (other, other_requests):
        with _redirect_feedback_server(other + "/final", redirect_code) as (base, requests):
            with pytest.raises(RuntimeError):
                submit_feedback(base, {"category": "other", "content": "private diagnostic"})
            assert len(requests) == 1
            assert not other_requests


def test_feedback_allows_legacy_http_and_same_origin_post_redirect(live_server):
    base, _ = live_server
    assert submit_feedback(base, {"category": "other", "content": "legacy HTTP"})["ok"]
    with _redirect_feedback_server("/final", 307) as (origin, requests):
        assert submit_feedback(origin, {"category": "other", "content": "same origin"})["id"] == 1
    assert [path for path, _ in requests] == ["/api/v1/feedback", "/final"]
    assert requests[0][1] == requests[1][1]


def test_feedback_checks_https_redirect_before_reusing_the_post_body():
    request = Request("https://feedback.example/api/v1/feedback", data=b"private", method="POST")
    handler = archives._HttpRedirectHandler(same_origin=True)
    with pytest.raises(URLError, match="HTTPS.*HTTP"):
        handler.redirect_request(request, None, 307, "redirect", {}, "http://feedback.example/receive")


def test_catalog_rejects_cleartext_assets_using_actual_transport_origin(monkeypatch):
    document = {"packs": [_addon(download_url=DEFAULT_SERVER_URL + "/asset.zip")]}

    def wire(final):
        return lambda req, **kwargs: _wire_response(final or req.full_url, 200, json.dumps(document).encode())

    monkeypatch.setattr(modular, "urlopen", wire(None))
    assert modular.fetch_addon_pack_catalog(DEFAULT_SERVER_URL)[0].download_url == DEFAULT_SERVER_URL + "/asset.zip"
    assert not modular.fetch_addon_pack_catalog("https://example.test")
    monkeypatch.setattr(modular, "urlopen", wire("https://example.test/api/v1/addon-packs"))
    assert not modular.fetch_addon_pack_catalog(DEFAULT_SERVER_URL)
    document["packs"][0]["download_url"] = "/asset.zip"
    assert modular.fetch_addon_pack_catalog(DEFAULT_SERVER_URL)[0].download_url == "https://example.test/asset.zip"


def test_signed_envelope_verifies_before_parsing_pack_rows(monkeypatch):
    source = "https://catalog.example"
    document = {"packs": [_addon()], "addon_archive_version": 2}
    signed = sign_pack_catalog(document, "addon-packs", seed_hex=_SEED.hex(), key_id=_KEY_ID)
    served = signed

    def open_response(request, **kwargs):
        assert request.get_header("X-desktopcompanion-addon-archive") == "2"
        return _wire_response(request.full_url, 200, json.dumps(served).encode())

    monkeypatch.setattr(modular, "urlopen", open_response)
    entry, = modular.fetch_addon_pack_catalog(source, public_keys=_KEYS, require_signature=True)
    assert entry.download_url == source + _addon()["download_url"]
    assert (entry.key, entry.size_bytes, entry.expanded_size_bytes, entry.archive_version) == ("shiyi/wide", 123, 456, 2)

    # Change fields that a caller would otherwise trust when resolving or installing the asset.
    for field, value in {
        "pet_id": "another", "addon_id": "alternate", "size_bytes": 124,
        "expanded_size_bytes": 457, "sha256": "e" * 64, "download_url": "/elsewhere.zip",
    }.items():
        served = {**signed, "packs": [_addon(**{field: value})]}
        with pytest.raises(RuntimeError, match="签名|校验"):
            modular.fetch_addon_pack_catalog(source, public_keys=_KEYS)

    for field, value in {
        "product": "DifferentProduct", "catalog_type": "hd-packs", "catalog_version": 2,
        "signature_key_id": "unpinned", "signature": "0" * 128, "addon_archive_version": 1,
    }.items():
        served = {**signed, field: value}
        with pytest.raises(RuntimeError, match="校验"):
            modular.fetch_addon_pack_catalog(source, public_keys=_KEYS)

    served = document
    assert modular.fetch_addon_pack_catalog(source, public_keys=_KEYS)
    monkeypatch.setenv("DESKTOP_COMPANION_REQUIRE_SIGNED_CATALOGS", "1")
    with pytest.raises(RuntimeError, match="校验"):
        modular.fetch_addon_pack_catalog(source, public_keys=_KEYS)


def test_server_serves_signed_catalog_bytes_without_rewriting_urls(live_http_server, live_server, tmp_path):
    base, config = live_server
    live_http_server.app.config = replace(config, signed_pack_catalog_dir=tmp_path)
    rows = _addon(size_bytes=None)
    payload = {"packs": [rows], "addon_archive_version": 2}
    signed = sign_pack_catalog(payload, "addon-packs", seed_hex=_SEED.hex(), key_id=_KEY_ID)
    body = json.dumps(signed, indent=2).encode()
    (tmp_path / "addon-packs-v2.json").write_bytes(body)
    url = base + "/api/v1/addon-packs"
    status, headers, received = _request(url, headers={"X-DesktopCompanion-Addon-Archive": "2"})
    assert (status, received) == (200, body)
    assert headers["Vary"] == "X-DesktopCompanion-Addon-Archive"
    assert _request(url)[0] == 503
    entry, = modular.fetch_addon_pack_catalog(base, public_keys=_KEYS, require_signature=True)
    assert entry.size_bytes is None

    signed_hd = sign_pack_catalog(
        {"packs": [{key: value for key, value in rows.items() if key != "addon_id"}]},
        "hd-packs", seed_hex=_SEED.hex(), key_id=_KEY_ID,
    )
    (tmp_path / "hd-packs.json").write_text(json.dumps(signed_hd), encoding="utf-8")
    assert hd.fetch_hd_pack_catalog(base, public_keys=_KEYS, require_signature=True)[0].pet_id == "shiyi"

    variant = {"tier": "hd", "size_bytes": 123, "sha256": _SHA, "download_url": "/downloads/hd-packs/shiyi.zip"}
    signed_store = sign_pack_catalog(
        {"pets": [{"pet_id": "shiyi", "variants": {"hd": variant}}]},
        "pet-store", seed_hex=_SEED.hex(), key_id=_KEY_ID,
    )
    (tmp_path / "pet-store.json").write_text(json.dumps(signed_store), encoding="utf-8")
    store_entry, = fetch_pet_store_catalog(base, public_keys=_KEYS, require_signature=True)
    assert store_entry.variants["hd"].download_url == base + variant["download_url"]


def test_pet_store_alternate_install_feed_requires_signature_under_strict_policy(monkeypatch):
    source = "https://catalog.example"
    hd_variant = {
        "tier": "hd", "size_bytes": 200, "sha256": _SHA,
        "download_url": "/downloads/hd-packs/shiyi.zip",
    }
    payload = {"pets": [{"pet_id": "shiyi", "variants": {"hd": hd_variant}}]}
    served = payload

    def opener(request, **kwargs):
        return _wire_response(request.full_url, 200, json.dumps(served).encode())

    assert fetch_pet_store_catalog(source, opener=opener)[0].variants["hd"].size_bytes == 200
    monkeypatch.setenv("DESKTOP_COMPANION_REQUIRE_SIGNED_CATALOGS", "1")
    with pytest.raises(RuntimeError, match="校验"):
        fetch_pet_store_catalog(source, opener=opener)
    signed = sign_pack_catalog(payload, "pet-store", seed_hex=_SEED.hex(), key_id=_KEY_ID)
    served = signed
    assert fetch_pet_store_catalog(source, opener=opener, public_keys=_KEYS)[0].variants["hd"].sha256 == _SHA
    for pet_id, tier, variant in (
        ("other", "hd", hd_variant),
        ("shiyi", "uhd", {**hd_variant, "tier": "uhd"}),
        ("shiyi", "hd", {**hd_variant, "size_bytes": None}),
        ("shiyi", "hd", {**hd_variant, "sha256": "e" * 64}),
    ):
        served = {**signed, "pets": [{"pet_id": pet_id, "variants": {tier: variant}}]}
        with pytest.raises(RuntimeError, match="校验"):
            fetch_pet_store_catalog(source, opener=opener, public_keys=_KEYS)


@pytest.mark.parametrize("kind", ["hd-packs", "music-packs", "pet-store"])
def test_signed_install_rejects_an_archive_with_the_wrong_expanded_size(tmp_path, monkeypatch, kind):
    source = "https://catalog.example"
    file_url = source + "/downloads/pack.zip"
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("asset.dat", b"four")
    raw = data.getvalue()
    asset = {
        "download_url": file_url, "sha256": hashlib.sha256(raw).hexdigest(),
        "size_bytes": len(raw), "expanded_size_bytes": 5,
    }
    if kind == "pet-store":
        document = {"pets": [{"pet_id": "sample", "variants": {"hd": {"tier": "hd", **asset}}}]}
    else:
        id_field = "pet_id" if kind == "hd-packs" else "pack_id"
        document = {"packs": [{id_field: "sample", **asset}]}
    signed = sign_pack_catalog(document, kind, seed_hex=_SEED.hex(), key_id=_KEY_ID)
    catalog_url = source + f"/api/v1/{kind}"
    requested = []

    def opener(request, **kwargs):
        requested.append(request.full_url)
        if request.full_url == catalog_url:
            return _wire_response(catalog_url, 200, json.dumps(signed).encode())
        assert request.full_url == file_url
        return _wire_response(file_url, 200, raw)

    target_root = tmp_path / "packs"
    original = target_root / "sample" / "existing.dat"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"existing")

    def unexpected_extraction(*args, **kwargs):
        pytest.fail("extraction started before checking signed expanded size")

    monkeypatch.setattr(zipfile.ZipFile, "open", unexpected_extraction)
    options = {"require_signature": True, "public_keys": _KEYS}
    with pytest.raises(ValueError, match="解压大小校验失败"):
        if kind == "hd-packs":
            entry, = hd.fetch_hd_pack_catalog(source, opener=opener, **options)
            assert entry.expanded_size_bytes == 5
            hd.download_and_install_hd_pack(entry, target_root, opener=opener)
        elif kind == "music-packs":
            monkeypatch.setattr(modular, "urlopen", opener)
            entry, = modular.fetch_music_pack_catalog(source, **options)
            assert entry.expanded_size_bytes == 5
            modular.download_and_install_music_pack(entry, target_root)
        else:
            entry, = fetch_pet_store_catalog(source, opener=opener, **options)
            variant = entry.variants["hd"]
            assert variant.expanded_size_bytes == 5
            download_and_install_store_pack(entry.pet_id, variant, target_root, opener=opener)
    assert requested == [catalog_url, file_url]
    assert list(target_root.iterdir()) == [original.parent]
    assert original.read_bytes() == b"existing"


def test_server_cli_overrides_retain_signed_catalog_directory(tmp_path, monkeypatch):
    signed_dir = tmp_path / "signed"
    data_dir = tmp_path / "new-data"
    monkeypatch.setenv("COMPANION_SIGNED_PACK_CATALOG_DIR", str(signed_dir))
    observed = []

    def create_server(config):
        observed.append(config)
        return SimpleNamespace(serve_forever=lambda: None, server_close=lambda: None)

    monkeypatch.setattr(server, "create_server", create_server)
    assert server.main(["--host", "127.0.0.2", "--port", "0", "--data-dir", str(data_dir)]) == 0
    config, = observed
    assert (config.host, config.port, config.data_dir) == ("127.0.0.2", 0, data_dir.resolve())
    assert config.signed_pack_catalog_dir == signed_dir.resolve()


@pytest.mark.parametrize("reported", [None, 0, "0"])
def test_unknown_download_total_is_none_until_size_is_observed(monkeypatch, reported):
    document = {"packs": [_addon(size_bytes=reported)]}
    monkeypatch.setattr(
        modular, "urlopen",
        lambda request, **kwargs: _wire_response(request.full_url, 200, json.dumps(document).encode()),
    )
    pack, = modular.fetch_addon_pack_catalog(DEFAULT_SERVER_URL)
    assert pack.size_bytes is None
    sink = io.BytesIO()
    seen = []
    data = b"abc"
    assert archives.stream_download(
        io.BytesIO(data), sink, max_bytes=10, expected_size=pack.size_bytes, chunk_size=2,
        progress_cb=lambda read, total: seen.append((read, total)),
    )[0] == len(data)
    assert seen == [(2, None), (3, None)]
    assert sink.getvalue() == data


def test_unknown_size_uses_large_install_modal_before_claiming_task(application):
    host = application
    _catalog(host, size=None)
    prompts = []
    _choose_button(host.qapp, "取消", prompts)
    assert not host.addon_packs.start_download("shiyi", "wide")
    assert host.addon_packs.task_for("shiyi", "wide").phase == "idle"
    assert "未知" in prompts[0][1]


def test_confirm_unknown_revalidates_even_when_destination_alias_keeps_same_spelling(tmp_path, monkeypatch):
    path = tmp_path / "alias"
    real_resolve = Path.resolve
    destination = tmp_path / "before"
    request = InstallRequest(path, "pack", None, False)
    votes = []

    def resolve(self, *args, **kwargs):
        return destination if self == path else real_resolve(self, *args, **kwargs)

    def confirm(root, size, is_update):
        nonlocal destination
        votes.append((root, size, is_update))
        destination = tmp_path / "after"
        return len(votes) == 1

    monkeypatch.setattr(Path, "resolve", resolve)
    assert confirm_install_request(lambda: request, confirm, lambda: None) is None
    assert votes == [(path, None, False)] * 2


def _make_zip(path, *contents):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in contents:
            archive.writestr(name, content)


def test_extract_checks_archive_expansion_and_backup_reserve_before_writing(tmp_path, monkeypatch):
    archive = tmp_path / "archive.zip"
    _make_zip(archive, ("frame.webp", b"x" * 100))
    backup_target = tmp_path / "current"
    backup_target.mkdir()
    (backup_target / "old.webp").write_bytes(b"x" * 80)
    staged = tmp_path / "staged"
    monkeypatch.setattr(archives.shutil, "disk_usage", lambda _: SimpleNamespace(free=179))
    with pytest.raises(ValueError, match="磁盘空间不足"):
        archives.safe_extract_zip(archive, staged, max_entries=2, max_bytes=150, existing_dir=backup_target)
    assert not staged.exists()
    assert (backup_target / "old.webp").stat().st_size == 80
    monkeypatch.setattr(archives.shutil, "disk_usage", lambda _: SimpleNamespace(free=180))
    archives.safe_extract_zip(archive, staged, max_entries=2, max_bytes=150, existing_dir=backup_target)
    assert (staged / "frame.webp").stat().st_size == 100


def test_extract_uses_the_target_volume_instead_of_free_space_on_the_archive_volume(tmp_path, monkeypatch):
    archive = tmp_path / "archive.zip"
    _make_zip(archive, ("frame.webp", b"x" * 100))
    staging_parent = tmp_path / "other-volume"
    staging_parent.mkdir()
    real_stat = Path.stat
    monkeypatch.setattr(
        Path, "stat",
        lambda self, *a, **k: (
            SimpleNamespace(st_dev=-1) if self == staging_parent and k.get("follow_symlinks", True)
            else real_stat(self, *a, **k)
        ),
    )
    probed = []

    def usage(path):
        probed.append(path)
        return SimpleNamespace(free=99 if path == staging_parent else 1000)

    monkeypatch.setattr(archives.shutil, "disk_usage", usage)
    with pytest.raises(ValueError, match="磁盘空间不足"):
        archives.safe_extract_zip(archive, staging_parent / "staged", max_entries=2, max_bytes=150)
    assert probed == [archive.parent, staging_parent]


def test_server_negotiates_large_addon_catalog_with_legacy_clients(live_http_server, live_server):
    base, _ = live_server
    gib = 1024**3
    store = live_http_server.app.addon_packs
    store._write_raw_packs([
        _addon(addon_id="wide-legacy"),
        _addon(addon_id="wide-large", size_bytes=7 * gib, expanded_size_bytes=8 * gib, archive_members=7500),
        _addon(addon_id="wide-expanded", size_bytes=2 * gib, expanded_size_bytes=3 * gib),
    ])
    status, headers, body = _request(base + "/api/v1/addon-packs")
    assert status == 200
    assert headers["Vary"] == "X-DesktopCompanion-Addon-Archive"
    assert [row["addon_id"] for row in json.loads(body)["packs"]] == ["wide-legacy"]
    assert [entry.addon_id for entry in modular.fetch_addon_pack_catalog(base)] == [
        "wide-legacy", "wide-large", "wide-expanded",
    ]
    assert modular._MAX_ADDON_PACK_BYTES == server._ADDON_ARCHIVE_BYTES == 8 * gib
    assert modular._MAX_ADDON_ENTRIES == server._ADDON_ARCHIVE_MEMBERS == 8192
    assert modular._MAX_ADDON_MEMBER_BYTES == server._ADDON_MEMBER_BYTES == 256 * 1024**2


def test_truncated_addon_rejected_at_upload_and_publication_preserves_legacy_feeds(tmp_path):
    store = server.AddonPackStore(tmp_path / "server")
    legacy = _addon(addon_id="legacy")
    del legacy["expanded_size_bytes"]
    store._write_raw_packs([legacy])
    archive = tmp_path / "new.zip"
    _make_zip(archive, ("addon.json", b"{}"))
    truncated = archive.read_bytes()[:-22]
    with pytest.raises(ValueError, match="ZIP"):
        store.save_upload_stream("new.zip", io.BytesIO(truncated), len(truncated), len(truncated))
    pending = store.pending_dir / "new.zip"
    assert not pending.exists()
    # A file staged by an older server must pass the same check on publication.
    pending.write_bytes(truncated)
    with pytest.raises(ValueError, match="ZIP"):
        store.upsert_pack({"pet_id": "shiyi", "addon_id": "new", "filename": "new.zip"}, "")
    for extended in (False, True):
        rows = store.public_catalog("", extended=extended)["packs"]
        assert [row["addon_id"] for row in rows] == ["legacy"]


def test_zip64_addon_admits_the_same_validated_archive_on_client_and_server(tmp_path, monkeypatch):
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 128)
    archive = tmp_path / "wide.zip"
    _make_zip(archive, ("wide/addon.json", b"{}"), ("wide/atlas.webp", b"x" * 1024))
    with archive.open("rb") as handle:
        metadata = server.AddonPackStore(tmp_path / "server")._archive_metadata(handle, archive.stat().st_size)
    assert metadata == {"archive_members": 2, "expanded_size_bytes": 1026}
    destination = modular._safe_extract_modular_zip(
        archive, tmp_path, "wide", "addon.json", pack_name="test", large_addon=True,
        expanded_size_bytes=metadata["expanded_size_bytes"],
    )
    assert (destination / "atlas.webp").read_bytes() == b"x" * 1024


@pytest.mark.parametrize("limit", ["member", "count", "expanded"])
def test_extended_addon_enforces_distinct_archive_limits_on_both_sides(tmp_path, monkeypatch, limit):
    fields = {
        "member": ("_MAX_ADDON_MEMBER_BYTES", "_ADDON_MEMBER_BYTES", 97),
        "count": ("_MAX_ADDON_ENTRIES", "_ADDON_ARCHIVE_MEMBERS", 1),
        "expanded": ("_MAX_ADDON_PACK_BYTES", "_ADDON_ARCHIVE_BYTES", 280),
    }
    client_field, server_field, cap = fields[limit]
    monkeypatch.setattr(modular, client_field, cap)
    monkeypatch.setattr(server, server_field, cap)
    tmp_zip = tmp_path / "wide.zip"
    _make_zip(tmp_zip, ("addon.json", b"z" * 240), ("atlas.webp", b"x" * 49))
    assert tmp_zip.stat().st_size < 280
    with pytest.raises(ValueError, match="超过|archive limits"):
        modular._safe_extract_modular_zip(
            tmp_zip, tmp_path, "wide", "addon.json", pack_name="test", large_addon=True,
        )
    assert not (tmp_path / "wide").exists()
    with pytest.raises(ValueError, match="超过"):
        with tmp_zip.open("rb") as handle:
            server.AddonPackStore(tmp_path / "server")._archive_metadata(handle, tmp_zip.stat().st_size)
