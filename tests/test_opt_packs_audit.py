"""Regression checks for pack I/O, storage handoff and updater hot paths."""

from __future__ import annotations

from dataclasses import replace
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

import pytest
from PySide6.QtCore import QObject

from pack_support import dynamic_manifest, write_fixture_atlases, write_manifest
from shiyi_desktop_pet import (
    _pack_archive_io as archive, _predecessor, addon_pack, hd_pack_service as hd,
    modular_pack_service as modular, pet_store_service as store, storage_service as storage,
    update_service as update,
)
from shiyi_desktop_pet.pet_registry import PetRegistry


URL = "https://example.test/pack"
SHA = "a" * 64


def _release(payload=b"setup"):
    return update.ReleaseManifest(
        version="99.0", download_url=URL, filename="setup.exe", size_bytes=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(), cas_objects_url_template=URL + "/{sha256}",
    )


@pytest.mark.parametrize("known_size", [True, False])
def test_installer_progress_is_timed_and_always_finishes(tmp_path, monkeypatch, known_size):
    chunk = 65536
    payload = b"x" * (chunk * 5)
    release = _release(payload)
    if not known_size:
        release = replace(release, size_bytes=0)
    ticks = iter([0, 0.04, 0.11, 0.12, 0.13, 0.14])
    monkeypatch.setattr(archive, "monotonic", lambda: next(ticks))
    events = []
    update.download_and_verify_installer(
        release, tmp_path, opener=lambda *a, **kw: io.BytesIO(payload),
        progress_cb=lambda *args: events.append(args),
    )
    total = len(payload) if known_size else None
    assert events == [(chunk, total), (3 * chunk, total), (len(payload), len(payload))]


def test_controller_limits_fast_installer_signals(tmp_path, monkeypatch, qapp):
    total = 100 * 1024**2

    def download(*args, progress_cb, **kwargs):
        for done in range(65536, total + 1, 65536):
            progress_cb(done, total)
        return tmp_path / "setup.exe"

    monkeypatch.setattr(archive, "monotonic", lambda: 1.0)
    controller = update.UpdateController(downloader=download)
    events = []
    controller._downloadProgress.connect(lambda *args: events.append(args))
    controller._run_download(_release(), None, threading.Event())
    controller.shutdown()
    assert events == [(65536, total), (total, total)]


def test_stream_download_space_budget_for_one_gib(tmp_path, monkeypatch):
    # Exercise the entire 16,384-chunk loop without hashing or allocating a GiB.
    chunk = b"x" * 65536
    chunks = iter([chunk] * 16384)
    response = SimpleNamespace(read=lambda n: next(chunks, b""))
    output = SimpleNamespace(write=len)
    hasher = SimpleNamespace(update=lambda data: None, hexdigest=lambda: SHA)
    monkeypatch.setattr(archive, "hashlib", SimpleNamespace(sha256=lambda: hasher))
    usage = Mock(return_value=SimpleNamespace(free=4 * 1024**3))
    monkeypatch.setattr(archive.shutil, "disk_usage", usage)
    assert archive.stream_download(response, output, disk_path=tmp_path, max_bytes=1024**3) == (1024**3, SHA)
    assert usage.call_count == 128


def test_cached_installer_bypasses_manifest_and_tree_walk(tmp_path, monkeypatch, qtbot):
    release = _release()
    path = tmp_path / release.filename
    path.write_bytes(b"setup")
    controller = update.UpdateController(updates_dir=tmp_path, install_dir=tmp_path)
    monkeypatch.setattr(controller, "_fetch_verified_manifest", lambda: release)
    fetch, plan = Mock(), Mock()
    monkeypatch.setattr(update, "fetch_release_files", fetch)
    monkeypatch.setattr(update, "compute_delta_plan", plan)
    controller._run_check(False)
    qtbot.waitUntil(lambda: controller.snapshot.phase == "ready")
    assert controller.snapshot.downloaded_path == path
    fetch.assert_not_called()
    plan.assert_not_called()


@pytest.mark.parametrize("mode,kind,ready", [
    ("full", "missing", False), ("full", "empty", False), ("full", "short", False),
    ("full", "dir", False), ("full", "file", True), ("delta", "dir", True),
    ("delta", "file", False), ("delta", "missing", False), ("full", "denied", False),
])
def test_update_completion_checks_artifact(tmp_path, monkeypatch, mode, kind, ready):
    path = tmp_path / "download"
    if kind == "dir":
        path.mkdir()
    if kind in ("empty", "short", "file"):
        path.write_bytes({"empty": b"", "short": b"x", "file": b"setup"}[kind])
    if kind == "denied":
        monkeypatch.setattr(update, "_path_info", Mock(side_effect=PermissionError("busy")))
    controller = update.UpdateController()
    controller._snapshot = update.UpdateSnapshot(phase="downloading", release=_release(), update_mode=mode)
    controller._downloading = True
    controller._on_download_finished(True, path, "", False)
    assert not controller._downloading
    assert controller.snapshot.phase == ("ready" if ready else "error")
    assert controller.snapshot.downloaded_path == (path if ready else None)


def _pet(root, pet_id):
    manifest = dynamic_manifest(pet_id)
    directory = write_manifest(root, manifest)
    write_fixture_atlases(directory, manifest)
    return directory


def _install(root, source, access, monkeypatch, kind="hd"):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as package:
        for path in source.iterdir():
            package.write(path, f"alpha/{path.name}")
    payload = data.getvalue()
    metadata = dict(download_url=URL, sha256=hashlib.sha256(payload).hexdigest(), size_bytes=len(payload))

    def opener(*args, **kwargs):
        return io.BytesIO(payload)

    if kind == "modular":
        monkeypatch.setattr(modular, "urlopen", opener)
        return modular._download_verify_and_swap(
            **metadata, target_dir=root / "alpha", expected_root_name="alpha",
            required_manifest="pet.json", validator=lambda path: None, pack_name="fixture", file_access=access,
        )
    if kind == "store":
        return store.download_and_install_store_pack(
            "alpha", store.CloudPackVariant("standard", **metadata), root, file_access=access, opener=opener,
        )
    entry = hd.HdPackEntry("alpha", "Alpha", **metadata)
    return hd.download_and_install_hd_pack(entry, root, file_access=access, opener=opener)


@pytest.mark.parametrize("kind", ["hd", "store", "modular"])
def test_preserve_before_release_reuse_on_sharing_retry_and_cleanup_off_lock(
    qapp, qtbot, tmp_path, monkeypatch, kind,
):
    target = tmp_path / "packs" / "alpha"
    target.mkdir(parents=True)
    (target / "private").write_bytes(b"old")
    source = _pet(tmp_path / "stage", "alpha")
    owner = QObject()
    changes, attempts, cleanups, preparations = [], [], [], []
    prepare = _predecessor.prepare_predecessor
    move = archive.durable_pack_replace
    remove = hd.shutil.rmtree

    def trace_prepare(*args, **kwargs):
        assert not changes and hd._pack_swap_busy(target)
        assert not hd._PACK_INSTALL_LOCK._is_owned()
        proof = prepare(*args, **kwargs)
        assert (Path(proof["backup"]) / "manifest.json").is_file()
        preparations.append(proof)
        return proof

    def release(change):
        assert len(preparations) == 1
        changes.append(change)

    def transient(old, new):
        if old == target or old.parent.name == "contents":
            attempts.append(old)
            if len(attempts) in (1, 3):
                error = PermissionError("held")
                error.winerror = 32 if len(attempts) == 1 else 33
                raise error
        return move(old, new)

    def check_lock(path, *args, **kwargs):
        if Path(path).parent.name == ".tmp":
            cleanups.append(hd._PACK_INSTALL_LOCK._is_owned())
        return remove(path, *args, **kwargs)

    access = hd.PackFileAccess(owner, release=release)
    monkeypatch.setattr(_predecessor, "prepare_predecessor", trace_prepare)
    monkeypatch.setattr(archive, "durable_pack_replace", transient)
    monkeypatch.setattr(hd.shutil, "rmtree", check_lock)
    assert _install(target.parent, source, access, monkeypatch, kind) == target
    qtbot.waitUntil(lambda: not hd._pack_swap_busy(target))
    assert len(preparations) == len(changes) == 1 and len(attempts) == 5
    assert changes[0].committed and cleanups == [False]
    assert (Path(preparations[0]["backup"]) / "original" / "private").read_bytes() == b"old"
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("fault", ["late", "vault", "restore", "false_success", "cancel"])
def test_failed_publication_only_reopens_confirmed_original(qapp, tmp_path, monkeypatch, fault):
    target = tmp_path / "packs" / "alpha"
    target.mkdir(parents=True)
    (target / "private").write_bytes(b"old")
    source = _pet(tmp_path / "stage", "alpha")
    owner = QObject()
    changes = []

    def release(change):
        changes.append(change)
        if fault == "cancel":
            raise OSError("handoff refused")

    access = hd.PackFileAccess(owner, release=release)
    move = archive.durable_pack_replace

    def fail(old, new):
        if old.parent.name == "contents":
            error = OSError("publication failed")
            if fault in ("late", "vault"):
                error.winerror = 32
                if fault == "late":
                    backup = next(target.parent.glob(".previous-*"))
                    (backup / "late").write_bytes(b"user edit")
                else:
                    next((tmp_path / ".desktop-companion-preserved").rglob("private")).write_bytes(b"bad")
            raise error
        if old.name.startswith(".previous-"):
            if fault == "restore":
                raise OSError("restoration failed")
            if fault == "false_success":
                return
        move(old, new)

    monkeypatch.setattr(archive, "durable_pack_replace", fail)
    with pytest.raises((OSError, ValueError)):
        _install(target.parent, source, access, monkeypatch)
    [change] = changes
    unresolved = fault in ("restore", "false_success")
    assert change.finished.is_set() and change.blocks_playback == unresolved
    assert change.rolled_back != unresolved
    assert not hd._pack_swap_busy(target)
    if unresolved:
        assert change.outcome == "recovery_required" and not target.exists()
        assert next(target.parent.glob(".install-*.json")).exists()
        assert (next(target.parent.glob(".previous-*")) / "private").read_bytes() == b"old"
    else:
        assert (target / "private").read_bytes() == b"old"
        assert list(target.parent.iterdir()) == [target]
        if fault == "late":
            assert (target / "late").read_bytes() == b"user edit"


@pytest.mark.parametrize("native", [True, pytest.param(False, marks=pytest.mark.skipif(
    os.name != "nt", reason="Windows CRT error mapping",
))])
def test_exclusive_reader_released_before_retrying_inventory(tmp_path, qapp, monkeypatch, qtbot, native):
    target = tmp_path / "packs" / "alpha"
    target.mkdir(parents=True)
    (target / "original").write_bytes(b"old")
    owner = QObject()
    releases = []
    access = hd.PackFileAccess(owner, release=releases.append)
    inventory = _predecessor._inventory

    def busy(path, *args):
        if path == target and not releases:
            error = PermissionError(errno.EACCES, "exclusive reader")
            if native:
                error.winerror = 32
            raise error
        return inventory(path, *args)

    monkeypatch.setattr(_predecessor, "_inventory", busy)
    _install(target.parent, _pet(tmp_path / "stage", "alpha"), access, monkeypatch)
    qtbot.waitUntil(lambda: not hd._pack_swap_busy(target))
    assert len(releases) == 1 and releases[0].committed
    assert len(list((tmp_path / ".desktop-companion-preserved").rglob("manifest.json"))) == 1


def test_failed_quarantine_restore_blocks_playback(tmp_path, qapp, monkeypatch):
    target = tmp_path / "alpha"
    target.mkdir()
    owner = QObject()
    access = hd.PackFileAccess(owner)
    move = archive.durable_pack_replace

    def fail(old, new):
        if new == target:
            raise PermissionError("cannot restore")
        move(old, new)

    monkeypatch.setattr(archive, "durable_pack_replace", fail)
    with pytest.raises(OSError), access.changing(target, None) as change:
        with hd.quarantine_pack_directories((target,)):
            raise OSError("settings failed")
    assert change.blocks_playback and not change.rolled_back
    assert next(tmp_path.glob(".removal-*.json")).exists()
    monkeypatch.setattr(archive, "durable_pack_replace", move)
    assert not hd.cleanup_previous_packs(tmp_path)
    assert list(tmp_path.iterdir()) == [target]


def _controllers(tmp_path):
    legacy = hd.HdPackController(hd_root=tmp_path / "hd")
    cloud = store.PetStoreController(user_pets_root=tmp_path / "pets", hd_root=legacy.hd_root)
    cloud.bind_hd_controller(legacy)
    addon = modular.AddonPackController(addon_root=tmp_path / "addons")
    music = modular.MusicPackController(music_packs_root=tmp_path / "music")
    legacy._catalog = (hd.HdPackEntry("alpha", "Alpha", download_url=URL, sha256=SHA),)
    cloud.catalog = (store.CloudPetEntry("alpha", "Alpha", variants={
        tier: store.CloudPackVariant(tier, sha256=SHA, download_url=URL) for tier in ("standard", "hd")
    }),)
    addon._catalog = (modular.AddonPackEntry("alpha", "wide", "Wide", "", "", "", "", URL, SHA, 1),)
    music._catalog = (modular.MusicPackEntry("album", "Album", "", "", 1, "", URL, SHA, 1),)
    return legacy, cloud, addon, music


def test_only_current_cloud_preview_notifies_its_row(qapp, tmp_path, monkeypatch):
    _, cloud, *_ = _controllers(tmp_path)
    local = cloud.hd_root / "local"
    local.mkdir(parents=True)
    (local / "pet.json").write_bytes(b"{}")
    starts, rows, rebuilds = [], [], []
    monkeypatch.setattr(threading.Thread, "start", lambda thread: starts.append(thread.name))
    cloud.previewChanged.connect(rows.append)
    cloud.stateChanged.connect(lambda: rebuilds.append(True))
    entry = store.CloudPetEntry("alpha", "Alpha", preview_url=URL)
    cloud._on_catalog_finished((replace(entry, pet_id="local"), entry), "")
    assert cloud._preview_active == ("alpha", store._preview_fingerprint(entry))
    assert not cloud._preview_queue
    preview = object()
    cloud._on_preview_finished("alpha", "stale", preview)
    assert not rows and cloud.preview_for("alpha") is None
    cloud._on_preview_finished(*cloud._preview_active, preview)
    assert len(starts) == len(rebuilds) == 1
    assert rows == ["alpha"] and cloud.preview_for("alpha") is preview
    (local / "pet.json").unlink()
    cloud.record_variant_removed("local", "hd")
    assert cloud._preview_active[0] == "local"


def _receipt(directory, manifest, sha=SHA, size=41):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / manifest).write_text("{}", encoding="utf-8")
    (directory / archive.PACK_RECEIPT_NAME).write_text(
        json.dumps({"sha256": sha, "installed_size_bytes": size}), encoding="utf-8",
    )


def test_catalog_indexes_and_receipt_revisions(tmp_path, monkeypatch):
    legacy, cloud, addon, music = _controllers(tmp_path)
    target = legacy.hd_root / "alpha"
    _receipt(target, "pet.json")
    _receipt(cloud.user_pets_root / "alpha", "pet.json")
    _receipt(addon.pack_dir("alpha", "wide"), modular.ADDON_MANIFEST_NAME)
    _receipt(music.pack_dir("album"), modular.BUILTIN_MUSIC_CATALOG_NAME)
    read = Mock(wraps=hd._read_receipt)
    monkeypatch.setattr(hd, "_read_receipt", read)
    for _ in range(3):
        assert cloud.installed_sha256("alpha", "hd") == legacy.installed_sha256("alpha") == SHA
        assert not cloud.has_any_update("alpha") and not legacy.has_update("alpha")
        assert legacy.installed_size_bytes("alpha") == cloud.installed_size_bytes("alpha") == 41
        assert not addon.has_update(addon.catalog[0]) and not music.has_update(music.catalog[0])
        assert addon.installed_size_bytes("alpha", "wide") == music.installed_size_bytes("album") == 41
    assert read.call_count == 4
    for controller in (legacy, cloud, addon, music):
        assert list(controller._entries_by_id.values()) == list(controller._catalog)
    legacy.invalidate_installed_state()
    assert cloud.installed_size_bytes("alpha", "hd") == 41 and read.call_count == 5
    legacy._on_catalog_finished(True, legacy._catalog, "", False)
    assert legacy.installed_sha256("alpha") == SHA and read.call_count == 6
    cloud.record_variant_removed("alpha", "hd")
    assert legacy.installed_size_bytes("alpha") == 41 and read.call_count == 7
    legacy.set_hd_root(tmp_path / "other")
    assert not legacy.is_installed("alpha")
    _receipt(legacy.hd_root / "alpha", "pet.json", size=42)
    legacy._on_task_finished("alpha", True, "", False, False)
    assert legacy.is_installed("alpha") and legacy.installed_size_bytes("alpha") == 42


def test_install_gate_observes_new_manifest_after_cached_miss(tmp_path, monkeypatch):
    legacy, cloud, addon, music = _controllers(tmp_path)
    assert not cloud.is_hd_installed("alpha") and not legacy.is_installed("alpha")
    assert not addon.is_installed("alpha", "wide") and not music.is_installed("album")
    _receipt(legacy.hd_root / "alpha", "pet.json")
    _receipt(addon.pack_dir("alpha", "wide"), modular.ADDON_MANIFEST_NAME)
    _receipt(music.pack_dir("album"), modular.BUILTIN_MUSIC_CATALOG_NAME)
    observed = []

    def confirm(resolve, *args):
        observed.append(resolve().is_update)

    for module in (hd, store, modular):
        monkeypatch.setattr(module, "confirm_install_request", confirm)
    legacy.download_pack("alpha")
    cloud.download_variant("alpha", "hd")
    addon.start_download("alpha", "wide")
    music.start_download("album")
    assert observed == [True] * 4


def test_failed_thread_starts_leave_retryable_tasks(tmp_path, monkeypatch, qapp):
    legacy, cloud, addon, music = _controllers(tmp_path)
    controller = update.UpdateController(updates_dir=tmp_path)
    monkeypatch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError("thread unavailable")))
    for ctrl in (legacy, cloud, addon, music):
        ctrl.refresh_catalog()
        assert not ctrl.catalog_loading and ctrl.catalog_error == "thread unavailable"
    assert not legacy.download_pack("alpha")
    assert not cloud.download_variant("alpha", "hd")
    addon.start_download("alpha", "wide")
    music.start_download("album")
    assert not any(ctrl.is_busy for ctrl in (legacy, cloud, addon, music))
    assert not addon._active_entries and not music._active_entries
    assert not hd._pack_swap_busy(legacy.hd_root / "alpha")
    for task in (legacy.task_for("alpha"), cloud.task_for("alpha"), addon.task_for("alpha", "wide"),
                 music.task_for("album")):
        assert task.phase == "error" and "thread unavailable" in task.message
    cloud._on_catalog_finished((store.CloudPetEntry("beta", "Beta", preview_url=URL),), "")
    assert cloud._preview_active is None and "thread unavailable" in cloud.catalog_error
    assert not controller.check_for_updates()
    assert not controller._checking and controller.snapshot.phase == "error"
    controller._on_check_finished(True, _release(), None, "", False)
    assert not controller.download_update()
    assert not controller._downloading and controller.snapshot.phase == "error"
    assert controller.has_update and controller.snapshot.message == "thread unavailable"


def test_addon_access_loss_is_pet_local_and_recovers(tmp_path, monkeypatch, qapp):
    root, addons = tmp_path / "pets", tmp_path / "addons"
    for pet_id in ("alpha", "beta"):
        _pet(root, pet_id)
        (addons / pet_id).mkdir(parents=True)
    registry = PetRegistry(root, None, addon_root=addons)
    iterdir = Path.iterdir

    def blocked(directory):
        if directory == addons / "alpha":
            raise PermissionError("temporary")
        return iterdir(directory)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "iterdir", blocked)
        assert addon_pack.discover_pet_addon_dirs(addons, "alpha") == ()
        snapshot = registry.refresh()
    assert snapshot.scan_complete and len(snapshot.pets) == 2
    assert snapshot.incomplete_addon_pet_ids == frozenset({"alpha"})
    assert not registry.refresh().incomplete_addon_pet_ids


def test_duplicate_audio_checks_are_local_to_one_manifest(tmp_path, monkeypatch):
    manifest = dynamic_manifest("alpha")
    for action in ("hello", "manualShowcase"):
        manifest["actions"][action]["audio"] = "shared.wav"
    directory = write_manifest(tmp_path, manifest)
    audio = directory / "shared.wav"
    audio.write_bytes(b"sample")
    original, calls = Path.stat, []

    def count(path, **kwargs):
        if path == audio:
            calls.append(kwargs)
        return original(path, **kwargs)

    monkeypatch.setattr(Path, "stat", count)
    PetRegistry._load_definition(directory, is_bundled=False)
    assert calls == [{"follow_symlinks": False}]
    audio.unlink()
    with pytest.raises(ValueError, match="audio file is missing"):
        PetRegistry._load_definition(directory, is_bundled=False)


@pytest.mark.parametrize("fault", ["write", "flush", "cancel", "replace", "edit", "unexpected"])
def test_migration_retires_only_owned_partial_prefix(tmp_path, monkeypatch, fault):
    source, target = tmp_path / "old", tmp_path / "new"
    pack = source / "pets" / "alpha"
    pack.mkdir(parents=True)
    original = pack / "pet.json"
    original.write_bytes(b'{"id":"alpha"}')
    controller = storage.StorageMigrationController(commit_callback=Mock())
    monkeypatch.setattr(storage, "_COPY_CHUNK_BYTES", 3)
    open_path = Path.open
    created = []

    class BrokenWriter:
        def __init__(self, path, stream):
            self.path, self.stream = path, stream

        def __enter__(self):
            created.append(self.path)
            return self

        def fileno(self):
            return self.stream.fileno()

        def write(self, data):
            if fault == "flush":
                return self.stream.write(data)
            written = self.stream.write(data[:3])
            if fault == "cancel":
                controller.stop()
                return written
            raise OSError("disk full")

        def flush(self):
            raise OSError("flush failed")

        def __exit__(self, *_):
            self.stream.close()
            if fault == "replace":
                self.path.rename(self.path.with_suffix(".original"))
                self.path.write_bytes(b'{"i')
            elif fault == "edit":
                self.path.write_bytes(b"new")
            elif fault == "unexpected":
                self.path.with_name("foreign").write_bytes(b"user")

    def open_stage(path, mode="r", *args, **kwargs):
        stream = open_path(path, mode, *args, **kwargs)
        if mode == "xb" and path.name == original.name:
            return BrokenWriter(path, stream)
        return stream

    monkeypatch.setattr(Path, "open", open_stage)
    controller._run_stage_copy(source, target)
    [partial] = created
    assert original.read_bytes() == b'{"id":"alpha"}'
    if fault in ("replace", "edit"):
        assert partial.read_bytes() == (b"new" if fault == "edit" else b'{"i')
    elif fault == "unexpected":
        assert not partial.exists() and partial.with_name("foreign").read_bytes() == b"user"
    else:
        assert not list(target.glob(".migrate-staging-*"))


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell helper")
def test_cleanup_failures_cannot_override_relaunch_or_recovery():
    # Run the real finalizer with throwing cleanup commands and a launch spy.
    finalizer = update.APPLY_SCRIPT.rsplit("} finally {", 1)[1]
    script = r"""
$ErrorActionPreference = 'Stop'
function Remove-StageTree { throw 'stage locked' }
function Remove-Item { throw 'helper locked' }
function Get-SafeAbsolutePath($path) { return $path }
function Start-Process { Write-Output 'launched' }
$mayRestart = $true
$RelaunchExe = 'C:\app\app.exe'
$ownsStage = $true
$stage = $null
foreach ($recovery in @($false, $true)) {
    try {} finally {
""" + finalizer + "\n}"
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr
    assert b"stage locked" in result.stderr and b"helper locked" in result.stderr
    assert result.stdout.split() == [b"launched"]
