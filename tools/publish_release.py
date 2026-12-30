"""Publish a PyInstaller onedir distribution and its Windows installer."""

from __future__ import annotations

import argparse
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any
import urllib.error
import urllib.parse
import urllib.request


ROOT = Path(__file__).absolute().parents[1]
if __package__ in ("", None):
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from server.desktop_companion_server.app import (
    MAX_RELEASE_FILES,
    MAX_RELEASE_HASHES,
    _path_mode,
    _release_path_parts,
    _serialize_release_files,
)
from shiyi_desktop_pet._release_signing import sign_release_manifest
from shiyi_desktop_pet.product import APP_IDENTIFIER, DEFAULT_RELEASE_KEY_ID


def _file_digest(path: Path) -> tuple[str, int]:
    for parent in (*reversed(path.parents), path):
        mode = _path_mode(parent)
        if not (stat.S_ISREG(mode) if parent == path else stat.S_ISDIR(mode)):
            raise ValueError(f"Invalid file or linked release path: {parent}")
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        return hashlib.file_digest(stream, "sha256").hexdigest(), size


def collect_distribution(dist_dir: Path) -> tuple[list[dict[str, Any]], dict[str, Path]]:
    root = dist_dir.absolute()
    for directory in (*reversed(root.parents), root):
        if not stat.S_ISDIR(_path_mode(directory)):
            raise ValueError(f"Invalid or linked distribution directory: {directory}")
    files: list[dict[str, Any]] = []
    objects: dict[str, Path] = {}

    def collect(directory: Path) -> None:
        for path in sorted(directory.iterdir()):
            mode = _path_mode(path)
            relative = path.relative_to(root).as_posix()
            if relative.casefold() == ".installed-manifest.json" and stat.S_ISREG(mode):
                continue  # Generated installer metadata, managed independently by the updater.
            _release_path_parts(relative)
            if stat.S_ISDIR(mode):
                collect(path)
            elif stat.S_ISREG(mode):
                digest, size = _file_digest(path)
                files.append({"path": relative, "sha256": digest, "size": size})
                objects.setdefault(digest, path)
            else:
                raise ValueError(f"Distribution contains a link or special file: {path}")

    collect(root)
    if not any(item["path"].casefold() == "desktopcompanion.exe" for item in files):
        raise ValueError("Distribution must contain DesktopCompanion.exe at its root")
    if len(files) > MAX_RELEASE_FILES:
        raise ValueError("Distribution exceeds the server's file count limit")
    return files, objects


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ReleasePublisher:
    def __init__(self, server_url: str) -> None:
        parsed = urllib.parse.urlsplit(server_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment):
            raise ValueError("Provide an http:// or https:// server URL")
        if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "::1"}:
            raise ValueError("Admin uploads require HTTPS or an SSH tunnel on 127.0.0.1 or [::1]")
        self.base_url = server_url.rstrip("/")
        # A local SSH tunnel must never send credentials through an HTTP proxy.
        proxy = urllib.request.ProxyHandler({}) if parsed.scheme == "http" else urllib.request.ProxyHandler()
        self.opener = urllib.request.build_opener(
            proxy, _NoRedirect(), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )

    def request_bytes(
        self, path: str, *, method: str = "GET", data: Any = None, headers: dict[str, str] | None = None,
    ) -> bytes:
        request = urllib.request.Request(self.base_url + path, data=data, method=method, headers=headers or {})
        try:
            with self.opener.open(request, timeout=120) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            with error:
                try:
                    detail = json.loads(error.read(16384)).get("error", "")
                except (ValueError, AttributeError):
                    detail = ""
            raise RuntimeError(f"{method} {path}: HTTP {error.code} {detail}".rstrip()) from error

    def request(
        self, path: str, *, method: str = "GET", data: Any = None, headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return json.loads(self.request_bytes(path, method=method, data=data, headers=headers))

    def post(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        return self.request(path, method="POST", data=json.dumps(data, ensure_ascii=False).encode("utf-8"),
                            headers={"Content-Type": "application/json"})

    def upload(self, endpoint: str, path: Path, digest: str, size: int) -> None:
        with path.open("rb") as stream:
            reply = self.request(endpoint, method="PUT", data=stream, headers={
                "Content-Length": str(size), "Content-Type": "application/octet-stream",
            })
        if reply.get("sha256") != digest or reply.get("size_bytes") != size:
            raise RuntimeError(f"Server did not confirm the uploaded bytes for {path.name}")


def publish_release(
    *, dist_dir: Path, installer_path: Path, version: str, notes: str, server_url: str, password: str,
    signing_key: Path | None = None, key_id: str = DEFAULT_RELEASE_KEY_ID,
) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,39}", version) or ".." in version:
        raise ValueError("Invalid release version")
    notes = notes.strip()
    if not password or len(notes) > 10000:
        raise ValueError("An admin password is required and notes must be at most 10000 characters")
    installer_path = installer_path.absolute()
    if installer_path.suffix.casefold() != ".exe":
        raise ValueError("The full installer must be an .exe")
    files, objects = collect_distribution(dist_dir)
    installer_digest, installer_size = _file_digest(installer_path)
    if not installer_size:
        raise ValueError("The full installer is empty")
    safe_version = version.replace("+", "_")
    installer_name = f"DesktopCompanion-{safe_version}-{installer_digest[:32]}-setup.exe"
    files_manifest = {"version": version, "total_bytes": sum(item["size"] for item in files), "files": files}
    files_manifest_sha256 = hashlib.sha256(_serialize_release_files(files_manifest)).hexdigest()
    manifest = {
        "version": version,
        "min_supported_version": "3.0.0",
        "mandatory": False,
        "notes": notes,
        "filename": installer_name,
        "sha256": installer_digest,
        "size_bytes": installer_size,
        "files_manifest_sha256": files_manifest_sha256,
    }
    if signing_key is not None:
        manifest["product"] = APP_IDENTIFIER
        manifest = sign_release_manifest(manifest, signing_key.read_text(encoding="utf-8-sig").strip(), key_id=key_id)

    publisher = ReleasePublisher(server_url)
    publisher.post("/admin/login", {"password": password})
    hashes = sorted(objects)
    sizes = {item["sha256"]: item["size"] for item in files}
    uploaded_count = 0
    for offset in range(0, len(hashes), MAX_RELEASE_HASHES):
        batch = hashes[offset:offset + MAX_RELEASE_HASHES]
        missing = publisher.post("/admin/api/release/objects/check", {"hashes": batch}).get("missing")
        if not isinstance(missing, list) or not set(batch).issuperset(missing):
            raise RuntimeError("Server returned invalid missing objects")
        for digest in missing:
            publisher.upload(f"/admin/api/release/object/{digest}", objects[digest], digest, sizes[digest])
            uploaded_count += 1

    publisher.upload(f"/admin/api/release/upload/{installer_name}", installer_path, installer_digest, installer_size)
    publisher.post("/admin/api/release/files", {"version": version, "files": files})
    publisher.post("/admin/api/release/metadata", manifest)
    latest = publisher.request("/api/v1/update/latest")
    served_files = publisher.request_bytes("/api/v1/update/files")
    if (latest.get("delta_available") is not False
            or latest.get("cas_objects_available") is not True
            or latest.get("cas_objects_url_template") != "/api/v1/update/objects/{sha256}"
            or any(latest.get(field) != value for field, value in manifest.items())
            or hashlib.sha256(served_files).hexdigest() != files_manifest_sha256):
        raise RuntimeError("Public installer metadata or CAS manifest failed verification")
    print(f"Published {version}: {len(files)} files, {uploaded_count}/{len(hashes)} objects uploaded")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, required=True)
    parser.add_argument("--installer-path", type=Path, required=True)
    parser.add_argument("--version", required=True)
    notes = parser.add_mutually_exclusive_group()
    notes.add_argument("--notes", default="")
    notes.add_argument("--notes-file", type=Path, help="UTF-8 release notes file")
    admin_url = os.environ.get("COMPANION_ADMIN_URL")
    parser.add_argument("--server-url", default=admin_url, required=not admin_url,
                        help="HTTPS or SSH tunnel URL. Defaults to COMPANION_ADMIN_URL")
    parser.add_argument("--password", help="Defaults to COMPANION_ADMIN_PASSWORD")
    parser.add_argument("--signing-key", type=Path, default=os.environ.get("COMPANION_RELEASE_SIGNING_KEY") or None,
                        help="Ed25519 seed hex file. Defaults to the COMPANION_RELEASE_SIGNING_KEY path")
    parser.add_argument("--key-id", default=DEFAULT_RELEASE_KEY_ID,
                        help="Release signing key ID (default: %(default)s)")
    args = parser.parse_args(argv)
    try:
        publish_release(
            dist_dir=args.dist_dir, installer_path=args.installer_path, version=args.version,
            notes=args.notes_file.read_text(encoding="utf-8-sig") if args.notes_file else args.notes,
            server_url=args.server_url, password=args.password or os.environ.get("COMPANION_ADMIN_PASSWORD", ""),
            signing_key=args.signing_key, key_id=args.key_id,
        )
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"Publish failed: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
