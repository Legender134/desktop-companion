"""Versioned, domain-separated signatures for resource pack catalogs."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
import re
from typing import Any

from ._release_signing import sign_bytes, verify_bytes
from .product import APP_IDENTIFIER, CATALOG_SIGNING_PUBLIC_KEYS


_SIGNED_FIELDS = frozenset({"product", "catalog_type", "catalog_version", "signature_key_id", "signature"})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CATALOG_IDENTITIES = {
    "addon-packs": ("pet_id", "addon_id"),
    "music-packs": ("pack_id",),
    "hd-packs": ("pet_id",),
    "pet-store": ("pet_id",),
}
_PET_TIERS = frozenset({"standard", "hd", "uhd"})
_DOMAIN = b"DesktopCompanion signed pack catalog\0"


def _validate_asset(asset: dict[str, Any]) -> None:
    digest = asset.get("sha256")
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        raise ValueError("Invalid catalog digest.")
    for field in ("size_bytes", "expanded_size_bytes"):
        size = asset.get(field)
        if size is not None and (type(size) is not int or size <= 0):
            raise ValueError("Invalid catalog asset size.")
    if "size_bytes" not in asset:
        raise ValueError("Catalog assets must declare their size or mark it unknown.")


def _canonical_catalog(envelope: Mapping[str, Any], kind: str) -> bytes:
    if (envelope.get("product") != APP_IDENTIFIER or envelope.get("catalog_type") != kind
            or type(envelope.get("catalog_version")) is not int or envelope["catalog_version"] != 1):
        raise ValueError("Invalid catalog product, type or version.")
    key_id = envelope.get("signature_key_id")
    if not isinstance(key_id, str) or not _KEY_ID.fullmatch(key_id):
        raise ValueError("Invalid catalog key ID.")
    rows = envelope.get("pets" if kind == "pet-store" else "packs")
    identity_fields = _CATALOG_IDENTITIES.get(kind)
    if not isinstance(rows, list) or identity_fields is None:
        raise ValueError("Invalid pack catalog.")
    identities = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid catalog pack.")
        identity = tuple(row.get(field) for field in identity_fields)
        if not all(isinstance(value, str) and _ID.fullmatch(value) for value in identity):
            raise ValueError("Invalid catalog asset ID.")
        folded_id = tuple(value.casefold() for value in identity)
        if folded_id in identities:
            raise ValueError("Duplicate catalog asset ID.")
        identities.add(folded_id)
        if kind == "pet-store":
            variants = row.get("variants")
            if not isinstance(variants, dict):
                raise ValueError("Invalid pet catalog variants.")
            for tier, variant in variants.items():
                if tier not in _PET_TIERS or not isinstance(variant, dict) or variant.get("tier") != tier:
                    raise ValueError("Invalid pet catalog tier.")
                _validate_asset(variant)
        else:
            _validate_asset(row)
    payload = {name: value for name, value in envelope.items() if name != "signature"}
    return _DOMAIN + json.dumps(
        payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("ascii")


def sign_pack_catalog(
    document: Mapping[str, Any], kind: str, *, seed_hex: str, key_id: str,
) -> dict[str, Any]:
    """Sign a catalog offline using the key paired with the client's pin."""
    envelope = dict(document, product=APP_IDENTIFIER, catalog_type=kind, catalog_version=1, signature_key_id=key_id)
    envelope["signature"] = sign_bytes(bytes.fromhex(seed_hex), _canonical_catalog(envelope, kind)).hex()
    return envelope


def catalog_signature_required(explicit: bool | None) -> bool:
    if explicit is not None:
        return explicit
    return os.environ.get("DESKTOP_COMPANION_REQUIRE_SIGNED_CATALOGS", "").strip() == "1"


def verified_catalog(
    data: bytes, kind: str, *, public_keys: Mapping[str, str] | None = None, require_signature: bool = False,
) -> dict[str, Any]:
    def unique_fields(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("Duplicate JSON catalog field.")
        return result

    try:
        envelope = json.loads(data.decode("utf-8"), object_pairs_hook=unique_fields)
        if not isinstance(envelope, dict):
            raise ValueError("Invalid catalog.")
        if not (_SIGNED_FIELDS & envelope.keys()):
            if require_signature:
                raise ValueError("A signed catalog is required.")
            return envelope
        keys = CATALOG_SIGNING_PUBLIC_KEYS if public_keys is None else public_keys
        key_id = envelope.get("signature_key_id")
        signature = envelope.get("signature")
        public_key = keys.get(key_id) if isinstance(key_id, str) else None
        if (not isinstance(signature, str) or not re.fullmatch(r"[0-9a-fA-F]{128}", signature)
                or not isinstance(public_key, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", public_key)
                or not verify_bytes(bytes.fromhex(public_key), _canonical_catalog(envelope, kind), bytes.fromhex(signature))):
            raise ValueError("Invalid catalog signature.")
        return envelope
    except (ValueError, RecursionError) as error:
        raise RuntimeError(f"资源包目录校验失败：{error}") from error
