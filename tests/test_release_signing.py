"""Release trust chain and shared resource I/O regressions."""

from __future__ import annotations

import hashlib
from http import HTTPStatus
import io
import json
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

import pytest

from shiyi_desktop_pet import update_service as updates
from shiyi_desktop_pet._pack_archive_io import cleanup_pack_staging, safe_extract_zip
from shiyi_desktop_pet._release_signing import (
    generate_keypair,
    public_key_from_seed,
    sign_bytes,
    sign_release_manifest,
    verify_bytes,
    verify_release_manifest,
)
from shiyi_desktop_pet.modular_pack_service import (
    AddonPackController,
    MusicPackController,
    _safe_extract_modular_zip,
)
from shiyi_desktop_pet.music_pack import UserMusicLibrary
from shiyi_desktop_pet.ui import updates_feedback_page


# RFC 8032 §7.1, TEST 1 through TEST 3.
_VECTORS = (
    (
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
    (
        "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
        "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a",
    ),
)
_SERVER = "https://updates.example.test"
_KEY_ID = "test-release"
_KEYS = {_KEY_ID: _VECTORS[0][1]}
_INSTALLER = b"sample installer bytes"
_FILES = b'{"files":[],"total_bytes":0,"version":"3.8.0"}'


@pytest.mark.parametrize("seed_hex,key_hex,message_hex,signature_hex", _VECTORS, ids=("TEST 1", "TEST 2", "TEST 3"))
def test_ed25519_rfc8032_vectors(seed_hex, key_hex, message_hex, signature_hex):
    seed, key, message, signature = map(bytes.fromhex, (seed_hex, key_hex, message_hex, signature_hex))
    assert public_key_from_seed(seed) == key
    assert sign_bytes(seed, message) == signature
    assert verify_bytes(key, message, signature)
    assert not verify_bytes(key, message + b"!", signature)


def test_ed25519_generated_keypair():
    seed, public_key = generate_keypair()
    assert len(seed) == len(public_key) == 32
    assert public_key == public_key_from_seed(seed)
    assert verify_bytes(public_key, b"sample", sign_bytes(seed, b"sample"))


def test_ed25519_rejects_noncanonical_scalar_and_invalid_points():
    _, key_hex, message_hex, signature_hex = _VECTORS[0]
    key, message, signature = map(bytes.fromhex, (key_hex, message_hex, signature_hex))
    order = 2**252 + 27742317777372353535851937790883648493
    scalar = int.from_bytes(signature[32:], "little")
    for invalid_scalar in (order, scalar + order):
        assert not verify_bytes(key, message, signature[:32] + invalid_scalar.to_bytes(32, "little"))
    assert not verify_bytes(key[:-1], message, signature)
    assert not verify_bytes(key, message, signature[:-1])
    noncanonical_point = (2**255 - 19).to_bytes(32, "little")
    assert not verify_bytes(noncanonical_point, message, signature)
    assert not verify_bytes(key, message, noncanonical_point + signature[32:])


def _manifest(files=_FILES, **fields):
    return sign_release_manifest({
        "version": "3.8.0",
        "min_supported_version": "3.7.0",
        "mandatory": False,
        "filename": "DesktopCompanion-Setup.exe",
        "download_url": "/downloads/DesktopCompanion-Setup.exe",
        "files_manifest_url": "/api/v1/update/files",
        "sha256": hashlib.sha256(_INSTALLER).hexdigest(),
        "size_bytes": len(_INSTALLER),
        "files_manifest_sha256": hashlib.sha256(files).hexdigest(),
        **fields,
    }, _VECTORS[0][0], key_id=_KEY_ID)


def _opener(data):
    return Mock(side_effect=lambda *_args, **_kwargs: io.BytesIO(data))


@pytest.mark.parametrize(("field", "change"), (
    ("format_version", 2),
    ("product", "DifferentProduct"),
    ("version", "3.8.1"),
    ("min_supported_version", "3.6.0"),
    ("mandatory", True),
    ("filename", "Other-Setup.exe"),
    ("sha256", "a" * 64),
    ("size_bytes", len(_INSTALLER) + 1),
    ("files_manifest_sha256", "b" * 64),
    ("signature_key_id", "other-key"),
))
def test_every_signed_manifest_field_is_bound(field, change):
    manifest = _manifest()
    keys = {**_KEYS, "other-key": _KEYS[_KEY_ID]}
    assert verify_release_manifest(manifest, keys)
    assert not verify_release_manifest({**manifest, field: change}, keys)


def test_latest_release_requires_signature_when_keys_are_configured():
    manifest = _manifest()
    valid = _opener(json.dumps(manifest).encode())
    release = updates.fetch_latest_release(_SERVER, public_keys=_KEYS, opener=valid)
    assert release.signature == manifest["signature"]
    assert release.signature_key_id == _KEY_ID
    assert release.files_manifest_sha256 == manifest["files_manifest_sha256"]

    unsigned = dict(manifest)
    unsigned.pop("signature")
    with pytest.raises(ValueError):
        updates.fetch_latest_release(_SERVER, public_keys=_KEYS, opener=_opener(json.dumps(unsigned).encode()))
    with pytest.raises(ValueError):
        updates.fetch_latest_release(_SERVER, public_keys={}, require_signature=True, opener=valid)
    with pytest.raises(ValueError):
        updates.fetch_latest_release(_SERVER, public_keys={_KEY_ID: _VECTORS[1][1]}, opener=valid)
    with pytest.raises(ValueError):
        updates.fetch_latest_release(_SERVER, public_keys=_KEYS, opener=_opener(json.dumps({
            **manifest, "mandatory": True,
        }).encode()))


def test_files_fetch_hashes_raw_json_and_requires_signed_digest():
    manifest = _manifest()
    release = updates.ReleaseManifest.from_dict(manifest, server_url=_SERVER)
    assert updates.fetch_release_files(release, public_keys=_KEYS, opener=_opener(_FILES)) == []
    with pytest.raises(ValueError):
        updates.fetch_release_files(release, public_keys=_KEYS, opener=_opener(_FILES + b"\n"))
    wrong_product = updates.ReleaseManifest.from_dict({**manifest, "product": "OtherProduct"}, server_url=_SERVER)
    with pytest.raises(ValueError, match="签名"):
        updates.fetch_release_files(wrong_product, public_keys=_KEYS, opener=_opener(_FILES))
    with pytest.raises(ValueError):
        updates.fetch_release_files(
            updates.ReleaseManifest(version=release.version, files_manifest_url=release.files_manifest_url),
            public_keys=_KEYS,
            opener=_opener(_FILES),
        )


@pytest.mark.parametrize("url", (
    "file:///C:/sample.txt",
    "ms-msdt:sample",
    r"\\sample\share\sample.txt",
    "//sample.example.test/download",
    "https://user:pass@sample.example.test/download",
))
def test_update_manifest_and_open_url_reject_unsafe_urls(url, monkeypatch):
    with pytest.raises(ValueError):
        updates.ReleaseManifest.from_dict({"version": "3.8.0", "download_url": url}, server_url=_SERVER)
    open_url = Mock()
    monkeypatch.setattr(updates_feedback_page, "QDesktopServices", SimpleNamespace(openUrl=open_url))
    release = updates.ReleaseManifest(version="3.8.0", download_url=url)
    page = SimpleNamespace(_updater=SimpleNamespace(snapshot=SimpleNamespace(release=release)))
    updates_feedback_page.UpdatesFeedbackPage._open_download_url(page)
    open_url.assert_not_called()


def test_installer_hard_limit_is_enforced_during_streaming(tmp_path, monkeypatch):
    assert updates._MAX_INSTALLER_BYTES == 1024 * 1024 * 1024
    monkeypatch.setattr(updates, "_MAX_INSTALLER_BYTES", 4)
    release = updates.ReleaseManifest(
        version="3.8.0", download_url=f"{_SERVER}/setup.exe", sha256=hashlib.sha256(_INSTALLER).hexdigest(),
    )
    with pytest.raises(ValueError):
        updates.download_and_verify_installer(release, tmp_path, opener=_opener(_INSTALLER))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("names", (
    ("track.ogg:extra",),
    ("CoN.ogg",),
    ("LPT9",),
    ("../track.ogg",),
    ("/track.ogg",),
    ("D:/track.ogg",),
    ("track.ogg.",),
    ("track.ogg ",),
    ("Track.ogg", "track.ogg"),
), ids=("ads", "device", "port", "traversal", "absolute", "drive", "trailing-dot", "space", "case-collision"))
@pytest.mark.parametrize("modular", (False, True), ids=("shared", "modular"))
def test_archive_checks_reject_unsafe_paths_before_extraction(names, modular, tmp_path):
    archive_path = tmp_path / "sample.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("manifest.json", "{}")
        for name in names:
            archive.writestr(name, b"sample")
    with pytest.raises(ValueError):
        if modular:
            _safe_extract_modular_zip(archive_path, tmp_path, "extracted", "manifest.json", pack_name="sample")
        else:
            safe_extract_zip(archive_path, tmp_path / "extracted", max_entries=20, max_bytes=1024)
    assert not (tmp_path / "extracted").exists()
    assert not (tmp_path / "track.ogg").exists()


@pytest.mark.parametrize("mode", (stat.S_IFLNK | 0o777, stat.S_IFIFO | 0o600, stat.S_IFREG | stat.S_ISUID | 0o600))
def test_archive_checks_reject_special_zip_entries(mode, tmp_path):
    archive_path = tmp_path / "sample.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        member = zipfile.ZipInfo("sample.txt")
        member.create_system = 3
        member.external_attr = mode << 16
        archive.writestr(member, "sample")
    with pytest.raises(ValueError):
        safe_extract_zip(archive_path, tmp_path / "extracted", max_entries=4, max_bytes=1024)
    assert not (tmp_path / "extracted").exists()


def test_cleanup_recognizes_both_previous_pack_suffix_lengths(tmp_path):
    for name in ("sample", ".previous-sample-1234abcd", ".previous-sample-1234abcdef", ".previous-sample-1234abcde"):
        (tmp_path / name).mkdir()
    cleanup_pack_staging(tmp_path, can_retire=lambda _backup, target: target == tmp_path / "sample")
    assert {path.name for path in tmp_path.iterdir()} == {"sample", ".previous-sample-1234abcde"}


def test_modular_removal_rejects_out_of_root_ids(tmp_path):
    root = tmp_path / "packs"
    (root / "pet").mkdir(parents=True)
    sentinel = tmp_path / "sample" / "keep.txt"
    sentinel.parent.mkdir()
    sentinel.write_text("sample", encoding="utf-8")
    addon = AddonPackController(addon_root=root)
    music = MusicPackController(music_packs_root=root)
    assert not addon.remove_pack("pet", "../../sample")
    assert not music.remove_pack("../sample")
    assert sentinel.is_file()


@pytest.mark.parametrize("filename", ("../sample.ogg", "sample.ogg:extra", "AUX.ogg", "sample.ogg "))
def test_remove_track_rejects_unsafe_indexed_filenames(filename, tmp_path):
    library = UserMusicLibrary(tmp_path)
    slot = tmp_path / "pet" / "form"
    slot.mkdir(parents=True)
    sentinel = slot.parent / "sample.ogg"
    sentinel.write_bytes(b"sample")
    index = slot / "library.json"
    original = json.dumps({"tracks": [{"id": "track", "title": "sample", "file": filename}]})
    index.write_text(original, encoding="utf-8")
    assert not library.remove_track("pet", "form", "track")
    assert sentinel.read_bytes() == b"sample"
    assert index.read_text(encoding="utf-8") == original


def test_server_preserves_signature_and_serves_the_stored_canonical_files(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "server"))
    from desktop_companion_server.app import CompanionRequestHandler, ReleaseStore

    store = ReleaseStore(tmp_path)
    digest = hashlib.sha256(_INSTALLER).hexdigest()
    store.save_object(digest, io.BytesIO(_INSTALLER), len(_INSTALLER), 1024)
    entry = {"path": "资源.txt", "sha256": digest, "size": len(_INSTALLER)}
    files = store.save_files({"version": "3.8.0", "files": [entry]})
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    manifest = _manifest(canonical)
    store.save_upload_stream(manifest["filename"], io.BytesIO(_INSTALLER), len(_INSTALLER), 1024)
    latest = store.save_metadata(manifest, _SERVER)
    saved = json.loads(store.manifest_path.read_bytes())
    assert verify_release_manifest(saved, _KEYS)
    assert verify_release_manifest(latest, _KEYS)
    assert latest["delta_available"] is False
    assert latest["cas_objects_available"] is True

    send_bytes = Mock()
    handler = SimpleNamespace(path="/api/v1/update/files", _send_bytes=send_bytes, server=SimpleNamespace(
        app=SimpleNamespace(releases=store),
    ))
    CompanionRequestHandler.do_GET(handler)
    status, body, *_ = send_bytes.call_args.args
    assert status == HTTPStatus.OK
    assert body == store.files_path.read_bytes() == canonical
    assert hashlib.sha256(body).hexdigest() == latest["files_manifest_sha256"]

    form = {name: manifest[name] for name in ("version", "min_supported_version", "mandatory", "filename", "sha256")}
    edited = store.save_metadata({**form, "notes": "Updated notes"}, _SERVER)
    assert edited["notes"] == "Updated notes"
    assert verify_release_manifest(edited, _KEYS)
    assert not verify_release_manifest(store.save_metadata({**form, "mandatory": True}, _SERVER), _KEYS)


@pytest.mark.parametrize("key_source", ("flag", "environment"))
def test_publisher_signs_the_server_files_payload(tmp_path, monkeypatch, key_source):
    from server.desktop_companion_server.app import ReleaseStore
    from tools import publish_release as publisher

    store = ReleaseStore(tmp_path / "releases")

    class LocalPublisher:
        def __init__(self, server_url):
            assert server_url == _SERVER

        def post(self, path, data):
            if path == "/admin/login":
                return {}
            if path == "/admin/api/release/objects/check":
                return {"missing": store.missing_objects(data["hashes"])}
            if path == "/admin/api/release/files":
                return store.save_files(data)
            assert path == "/admin/api/release/metadata"
            return store.save_metadata(data, _SERVER)

        def upload(self, endpoint, path, digest, size):
            if endpoint.startswith("/admin/api/release/object/"):
                with path.open("rb") as stream:
                    store.save_object(digest, stream, size, 1024)
            else:
                filename = f"DesktopCompanion-3.8.0-{digest[:32]}-setup.exe"
                assert endpoint == f"/admin/api/release/upload/{filename}"
                with path.open("rb") as stream:
                    store.save_upload_stream(filename, stream, size, 1024)

        def request(self, path):
            assert path == "/api/v1/update/latest"
            return store.get_manifest(_SERVER)

        def request_bytes(self, path):
            assert path == "/api/v1/update/files"
            return store.files_path.read_bytes()

    monkeypatch.setattr(publisher, "ReleasePublisher", LocalPublisher)
    monkeypatch.delenv("COMPANION_RELEASE_SIGNING_KEY", raising=False)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "DesktopCompanion.exe").write_bytes(b"sample executable bytes")
    (dist / ".installed-manifest.json").write_text('{"files":["DesktopCompanion.exe"]}', encoding="utf-8")
    installer = tmp_path / "sample-setup.exe"
    installer.write_bytes(_INSTALLER)
    seed_file = tmp_path / "test-seed.txt"
    seed_file.write_text(_VECTORS[0][0], encoding="utf-8")
    args = [
        "--dist-dir", str(dist), "--installer-path", str(installer), "--version", "3.8.0",
        "--server-url", _SERVER, "--password", "test-password", "--key-id", _KEY_ID,
    ]
    if key_source == "flag":
        args.extend(("--signing-key", str(seed_file)))
    else:
        monkeypatch.setenv("COMPANION_RELEASE_SIGNING_KEY", str(seed_file))

    assert publisher.main(args) == 0
    latest = store.get_manifest(_SERVER)
    assert verify_release_manifest(latest, _KEYS)
    assert hashlib.sha256(store.files_path.read_bytes()).hexdigest() == latest["files_manifest_sha256"]
    assert [item["path"] for item in store.current_files()["files"]] == ["DesktopCompanion.exe"]
