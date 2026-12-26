"""Content evidence for replacing packs and individual migrated files."""

from __future__ import annotations

from collections.abc import Callable
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
from uuid import uuid4

from ._migration_retirement import file_identity, reject_named_streams, retire_verified_file
from ._pack_archive_io import (
    PACK_RECEIPT_NAME, PackInventory, checked_directory, pack_content_digest, path_info,
    sync_pack_directory, valid_install_transaction_id,
)


def preservation_directory(vault: Path, target: Path, transaction_id: str) -> Path:
    if not valid_install_transaction_id(transaction_id):
        raise ValueError("Invalid preservation transaction")
    key = hashlib.sha256(str(target.absolute()).encode("utf-8")).hexdigest()[:16]
    return vault.absolute() / transaction_id / key


def _identity(path: Path) -> list[int] | None:
    checked_directory(path.parent)
    info = path_info(path)
    if info is None:
        return None
    actual = path.stat()
    if not actual.st_ino or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise OSError(f"无法确认原件身份：{path}")
    return [actual.st_dev, actual.st_ino, getattr(actual, "st_birthtime_ns", 0)]


def _inventory(path: Path, cancel: Callable[[], None] | None = None) -> tuple[PackInventory, int]:
    identity = _identity(path)
    if identity is None:
        raise FileNotFoundError(path)
    entries = PackInventory()
    if path.is_dir():
        _, size = pack_content_digest(path, cancel, inventory=entries)
    else:
        reject_named_streams(path)
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            entries.identities["."] = before
            size = before.st_size
            entries["."] = hashlib.file_digest(stream, "sha256").hexdigest()
            if (file_identity(before) != file_identity(os.fstat(stream.fileno()))
                    or file_identity(before) != file_identity(path.stat())):
                raise OSError(f"文件在读取时被替换：{path}")
    if identity != _identity(path):
        raise OSError(f"原件已发生变化：{path}")
    return entries, size


def _digest(entries: dict[str, str | None]) -> str:
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode("utf-8")).hexdigest()


def _manifest(proof: dict, entries: dict[str, str | None]) -> bytes:
    return json.dumps({**proof, "inventory": entries, "verified": True}, sort_keys=True).encode("utf-8")


def verify_predecessor_identity(path: Path, proof: dict | None) -> None:
    if _identity(path) != (proof["identity"] if proof is not None else None):
        raise OSError(f"目标身份已变化：{path}")


def prepare_predecessor(
    target: Path, candidate: Path | None, transaction_id: str, *, vault: Path,
    check_cancelled: Callable[[], None] | None = None,
    before_copy: Callable[[dict], None] | None = None,
    release_readers: Callable[[], None] | None = None,
) -> dict | None:
    """Return compact journal evidence. Keep the unbounded inventory outside the pack."""
    identity = _identity(target)
    if identity is None:
        return None
    try:
        entries, size = _inventory(target, check_cancelled)
    except OSError as error:
        # An exclusive Windows media reader may prevent even the initial
        # inventory. Only fall back before any preservation bytes are written.
        # The Windows CRT used by os.open can reduce a sharing violation
        # to EACCES without preserving the native error code.
        code = getattr(error, "winerror", None)
        crt_denial = os.name == "nt" and code is None and error.errno == errno.EACCES
        if release_readers is None or (code not in {32, 33} and not crt_denial):
            raise
        release_readers()
        entries, size = _inventory(target, check_cancelled)
    replacement = _inventory(candidate, check_cancelled)[0] if candidate is not None else None
    if replacement is not None and (entries["."] is None) != (replacement["."] is None):
        raise OSError(f"目标资源路径类型无效：{target}")
    proof = {
        "original": str(target.absolute()), "transaction_id": transaction_id,
        "identity": identity, "digest": _digest(entries), "backup": None,
    }
    if entries != replacement:
        directory = preservation_directory(vault, target, transaction_id)
        if directory.is_relative_to(target.absolute()) or (
            candidate is not None and directory.is_relative_to(candidate.absolute())
        ):
            raise OSError("保全目录与资源包重叠。")
        checked_directory(directory.parent, create=True)
        if shutil.disk_usage(directory.parent).free < size:
            raise OSError(f"没有足够的空间保全原件：{target}")
        if before_copy is not None and path_info(directory) is not None:
            # A crashed copy is evidence. Never merge it with a later attempt.
            directory = directory.with_name(f"{directory.name}-{uuid4().hex}")
        proof["backup"] = str(directory)
        if before_copy is not None:
            before_copy(proof)
        directory.mkdir()
        copy = directory / "original"
        for name, digest in entries.items():
            if check_cancelled is not None:
                check_cancelled()
            source, destination = target / name, copy / name
            checked_directory(source.parent)
            checked_directory(destination.parent)
            info = path_info(source)
            if info is None:
                raise FileNotFoundError(source)
            if digest is None:
                destination.mkdir()
                continue
            if not stat.S_ISREG(info.st_mode):
                raise OSError(f"原件不是普通文件：{source}")
            with source.open("rb") as reader, destination.open("xb") as writer:
                if not os.path.samestat(info, os.fstat(reader.fileno())):
                    raise OSError(f"原件已被替换：{source}")
                shutil.copyfileobj(reader, writer, 1024 * 1024)
                writer.flush()
                os.fsync(writer.fileno())
        if _inventory(copy, check_cancelled)[0] != entries:
            raise OSError(f"原件保全校验失败：{target}")
        # A copying record alone never authorizes retirement.
        with (directory / "manifest.json").open("xb") as record:
            record.write(_manifest(proof, entries))
            record.flush()
            os.fsync(record.fileno())
        sync_pack_directory(directory)
    verify_predecessor_identity(target, proof)
    return proof


def verify_predecessor(
    path: Path, proof: dict | None, *, successor: Path | None = None,
    allow_partial: bool = False, ignore_successor_receipt: bool = False,
) -> PackInventory:
    """Before retirement, prove every remaining byte still has a separate copy."""
    verify_predecessor_identity(path, proof)
    if proof is None:
        return PackInventory()
    expected = None
    if proof["backup"] is not None:
        directory = checked_directory(Path(proof["backup"]))
        expected, _ = _inventory(directory / "original")
        manifest = directory / "manifest.json"
        info = path_info(manifest)
        data = _manifest(proof, expected)
        if (info is None or not stat.S_ISREG(info.st_mode) or info.st_size != len(data)
                or manifest.read_bytes() != data):
            raise OSError(f"无法验证保全清单：{manifest}")
    elif successor is not None:
        expected, _ = _inventory(successor)
        if ignore_successor_receipt:
            expected.pop(PACK_RECEIPT_NAME, None)
    actual, _ = _inventory(path)
    if expected is None:
        expected = actual
    if (_digest(expected) != proof["digest"]
            or (not allow_partial and actual != expected)
            or not actual.items() <= expected.items()):
        raise OSError(f"原件或保全副本已发生变化：{path}")
    verify_predecessor_identity(path, proof)
    return actual


def retire_predecessor(
    path: Path, proof: dict, *, successor: Path, entries: PackInventory,
) -> None:
    """Only delete listed files, with the original and its copy both held open."""
    preserved = Path(proof["backup"]) / "original" if proof["backup"] else successor
    retire_pack_entries(path, proof["identity"], entries, preserved=preserved)


def retire_pack_entries(
    path: Path, identity: list[int], entries: PackInventory, *, preserved: Path | None,
) -> None:
    """Retire a verified inventory without ever sweeping later additions."""
    def check_root() -> None:
        if _identity(path) != identity:
            raise OSError(f"待清理的资源已被替换：{path}")

    for name, digest in entries.items():
        if digest is None:
            continue
        check_root()
        source = path / name
        copy = preserved / name if preserved is not None else None
        checked_directory(source.parent)
        if copy is not None:
            checked_directory(copy.parent)
        if path_info(source) is None or (copy is not None and path_info(copy) is None):
            raise OSError(f"缺少资源文件或保全副本：{source}")
        retire_verified_file(source, copy, entries.identities[name], digest)
    for name, digest in reversed(entries.items()):
        if digest is not None:
            continue
        check_root()
        directory = checked_directory(path / name)
        if name == "." and any(directory.iterdir()):
            raise OSError(f"保留含有新增文件的原目录：{directory}")
        if not os.path.samestat(entries.identities[name], directory.stat()):
            raise OSError(f"待清理的目录已被替换：{directory}")
        # NTFS streams are invisible to both iterdir and the rmdir emptiness check.
        reject_named_streams(directory)
        directory.rmdir()
