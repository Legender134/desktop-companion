"""RFC 8032 Ed25519 and the versioned DesktopCompanion release payload.

Private-key operations are for offline use. Python integer arithmetic is not
constant-time.
"""

from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha512
import json
import re
from secrets import token_bytes
from typing import Any

from .product import APP_IDENTIFIER


_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, -1, _P) % _P
_SQRT_MINUS_ONE = pow(2, (_P - 1) // 4, _P)
_KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_DIGEST = re.compile(r"[0-9a-f]{64}")

# Extended Edwards coordinates represent (X/Z, Y/Z), with T = X*Y/Z.
_Point = tuple[int, int, int, int]
_IDENTITY: _Point = (0, 1, 1, 0)
_BASE_X = 15112221349535400772501151409588531511454012693041857206046113283949847762202
_BASE_Y = 4 * pow(5, -1, _P) % _P
_BASE: _Point = (_BASE_X, _BASE_Y, 1, _BASE_X * _BASE_Y % _P)


def _add(left: _Point, right: _Point) -> _Point:
    x1, y1, z1, t1 = left
    x2, y2, z2, t2 = right
    a = (y1 - x1) * (y2 - x2) % _P
    b = (y1 + x1) * (y2 + x2) % _P
    c = 2 * _D * t1 * t2 % _P
    d = 2 * z1 * z2 % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _multiply(scalar: int, point: _Point) -> _Point:
    result = _IDENTITY
    while scalar:
        if scalar & 1:
            result = _add(result, point)
        point = _add(point, point)
        scalar >>= 1
    return result


def _equal(left: _Point, right: _Point) -> bool:
    return ((left[0] * right[2] - right[0] * left[2]) % _P == 0
            and (left[1] * right[2] - right[1] * left[2]) % _P == 0)


def _encode_point(point: _Point) -> bytes:
    x, y, z, _ = point
    inv_z = pow(z, -1, _P)
    sign = (x * inv_z % _P) & 1
    return ((y * inv_z % _P) | (sign << 255)).to_bytes(32, "little")


def _decode_point(encoded: bytes) -> _Point | None:
    value = int.from_bytes(encoded, "little")
    sign = value >> 255
    y = value & (2**255 - 1)
    if y >= _P:
        return None
    y_squared = y * y % _P
    denominator = (_D * y_squared + 1) % _P
    if not denominator:
        return None
    x_squared = (y_squared - 1) * pow(denominator, -1, _P) % _P
    x = pow(x_squared, (_P + 3) // 8, _P)
    if (x * x - x_squared) % _P:
        x = x * _SQRT_MINUS_ONE % _P
    if (x * x - x_squared) % _P or (x == 0 and sign):
        return None
    if (x & 1) != sign:
        x = _P - x
    return x, y, 1, x * y % _P


def _expand_seed(seed: bytes) -> tuple[int, bytes]:
    if len(seed) != 32:
        raise ValueError("An Ed25519 seed must be 32 bytes.")
    digest = sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar = (scalar & (2**254 - 8)) | 2**254
    return scalar, digest[32:]


def public_key_from_seed(seed: bytes) -> bytes:
    scalar, _ = _expand_seed(seed)
    return _encode_point(_multiply(scalar, _BASE))


def generate_keypair() -> tuple[bytes, bytes]:
    """Return a random 32-byte seed and its 32-byte public key."""
    seed = token_bytes(32)
    return seed, public_key_from_seed(seed)


def sign_bytes(seed: bytes, message: bytes) -> bytes:
    scalar, prefix = _expand_seed(seed)
    public_key = _encode_point(_multiply(scalar, _BASE))
    nonce = int.from_bytes(sha512(prefix + message).digest(), "little") % _L
    encoded_r = _encode_point(_multiply(nonce, _BASE))
    challenge = int.from_bytes(sha512(encoded_r + public_key + message).digest(), "little") % _L
    s = (nonce + challenge * scalar) % _L
    return encoded_r + s.to_bytes(32, "little")


def verify_bytes(public_key: bytes, message: bytes, signature: bytes) -> bool:
    if len(public_key) != 32 or len(signature) != 64:
        return False
    encoded_r, encoded_s = signature[:32], signature[32:]
    s = int.from_bytes(encoded_s, "little")
    if s >= _L:
        return False
    a = _decode_point(public_key)
    r = _decode_point(encoded_r)
    if a is None or r is None:
        return False
    cofactored_a = _multiply(8, a)
    if _equal(cofactored_a, _IDENTITY):
        return False  # Reject public keys with no prime-order component.
    challenge = int.from_bytes(sha512(encoded_r + public_key + message).digest(), "little") % _L
    left = _multiply(8 * s, _BASE)
    right = _add(_multiply(8, r), _multiply(challenge, cofactored_a))
    return _equal(left, right)


def canonical_release_payload(manifest: Mapping[str, Any]) -> bytes:
    """Serialize the signed fields with fixed types and deterministic JSON."""
    format_version = manifest.get("format_version", 1)
    if (type(format_version) is not int or format_version != 1
            or manifest.get("product", APP_IDENTIFIER) != APP_IDENTIFIER):
        raise ValueError("Unsupported release signing format or product.")
    payload: dict[str, Any] = {"format_version": format_version, "product": APP_IDENTIFIER}
    for name in ("version", "min_supported_version", "filename", "sha256", "files_manifest_sha256", "signature_key_id"):
        value = manifest.get(name)
        if not isinstance(value, str) or value != value.strip():
            raise ValueError(f"Invalid release field: {name}")
        payload[name] = value
    if not payload["version"] or not _KEY_ID.fullmatch(payload["signature_key_id"]):
        raise ValueError("Invalid release version or signing key ID.")
    for name in ("sha256", "files_manifest_sha256"):
        if not _DIGEST.fullmatch(payload[name]):
            raise ValueError(f"Invalid release digest: {name}")
    mandatory = manifest.get("mandatory")
    size_bytes = manifest.get("size_bytes")
    if type(mandatory) is not bool or type(size_bytes) is not int or size_bytes < 0:
        raise ValueError("Invalid release mandatory flag or size.")
    payload.update(mandatory=mandatory, size_bytes=size_bytes)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_release_manifest(manifest: Mapping[str, Any], seed_hex: str, *, key_id: str) -> dict[str, Any]:
    signed = dict(manifest)
    signed.setdefault("format_version", 1)
    signed.setdefault("product", APP_IDENTIFIER)
    signed["signature_key_id"] = key_id
    signed["signature"] = sign_bytes(bytes.fromhex(seed_hex), canonical_release_payload(signed)).hex()
    return signed


def verify_release_manifest(manifest: Mapping[str, Any], public_keys: Mapping[str, str]) -> bool:
    key_id = manifest.get("signature_key_id")
    signature = manifest.get("signature")
    if (not isinstance(key_id, str) or not _KEY_ID.fullmatch(key_id)
            or not isinstance(signature, str) or not re.fullmatch(r"[0-9a-fA-F]{128}", signature)):
        return False
    public_key = public_keys.get(key_id)
    if not isinstance(public_key, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", public_key):
        return False
    try:
        payload = canonical_release_payload(manifest)
    except ValueError:
        return False
    return verify_bytes(bytes.fromhex(public_key), payload, bytes.fromhex(signature))
