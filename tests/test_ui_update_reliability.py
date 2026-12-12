"""Regressions for update candidate visibility and single installer launch."""

import os

import pytest
from PySide6.QtGui import QDesktopServices

from shiyi_desktop_pet import update_service
from shiyi_desktop_pet.update_service import DeltaUpdatePlan, ReleaseManifest, UpdateController
from test_ui_surfaces import library, make_app


_DOWNLOAD_URL = "https://example.test/downloads/setup.exe"


def _manifest(version="3.10.0"):
    return ReleaseManifest(version=version, download_url=_DOWNLOAD_URL)


@pytest.fixture
def update_page(make_app, tmp_path):
    def build(**kwargs):
        app = make_app(auto_update_check_enabled=False)
        app.updater.shutdown()
        app.updater = updater = UpdateController(
            server_url="https://example.test",
            current_version="3.9.1",
            updates_dir=tmp_path / "updates",
            public_keys={},
            require_signature=False,
            **kwargs,
        )
        # The test controller never connects deltaApplyStarted to application quit.
        hub = app.ui.open_hub("updates_feedback")
        return hub, hub.page, updater

    return build


@pytest.mark.parametrize(("version", "offered"), [
    ("3.8.0", False),
    ("3.9.1", False),
    ("3.9.1.0", False),
    ("3.10.0", True),
])
def test_ui_r18_failed_recheck_keeps_only_strictly_newer_release(
    update_page, tmp_path, qtbot, monkeypatch, version, offered,
):
    release = _manifest(version)
    results = iter((release, OSError("模拟检查失败")))

    def fetch(_url):
        outcome = next(results)
        if isinstance(outcome, OSError):
            raise outcome
        return outcome

    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)
    downloaded = tmp_path / "downloaded.exe"
    downloaded.write_bytes(b"MZ-test")
    hub, page, updater = update_page(manifest_fetcher=fetch, downloader=lambda *_args, **_kwargs: downloaded)
    for expected_phase in ("available" if offered else "up_to_date", "error"):
        page.check_btn.click()
        qtbot.waitUntil(lambda: updater.snapshot.phase == expected_phase)
        assert updater.has_update is offered
        assert hub.update_badge.isVisible() is offered
        assert page.release_box.isVisible() is offered
        assert page.download_btn.isVisible() is offered
        assert page.browser_download_btn.isVisible() is offered

    # The controller and the browser command still enforce the version boundary
    # when invoked directly with the controls hidden.
    page._open_download_url()
    assert opened == ([_DOWNLOAD_URL] if offered else [])
    assert updater.download_update() is offered
    if offered:
        assert page.release_title.text() == f"新版本 v{version}"
        qtbot.waitUntil(lambda: updater.snapshot.phase == "ready")
        assert updater.snapshot.downloaded_path == downloaded


class _InstallerProcess:
    def __init__(self):
        self.exit_code = None
        self.polls = 0

    def poll(self):
        self.polls += 1
        return self.exit_code


def test_ui_fix_abnormal_installer_exit_allows_recheck(update_page, qtbot, tmp_path):
    installed = tmp_path / "verified.exe"
    installed.write_bytes(b"MZ-test")
    process = _InstallerProcess()
    _, page, updater = update_page(installer_launcher=lambda _: process, manifest_fetcher=lambda _: _manifest())
    updater._on_check_finished(True, _manifest(), installed, "", False)
    page.install_btn.click()
    assert not page.check_btn.isEnabled()
    process.exit_code = 1
    qtbot.waitUntil(page.check_btn.isEnabled)
    assert "异常退出" in page.update_message.text() and "1" in page.update_message.text()
    assert updater.check_for_updates()
    qtbot.waitUntil(lambda: updater.snapshot.phase == "available")


@pytest.mark.parametrize("track_process", [True, False])
def test_ui_r19_full_installer_blocks_reentry_and_can_check_again(update_page, qtbot, tmp_path, track_process):
    installed = tmp_path / "verified.exe"
    installed.write_bytes(b"MZ-test")
    process = _InstallerProcess() if track_process else None
    launches = []

    def launch(path):
        launches.append(path)
        assert updater.snapshot.phase == "installing"
        assert not page.install_btn.isEnabled()
        assert not updater.install_downloaded()
        page.install_btn.click()
        return process

    _, page, updater = update_page(installer_launcher=launch, manifest_fetcher=lambda _: _manifest("3.11.0"))
    delta_started = []
    reentries = []
    updater.deltaApplyStarted.connect(lambda: delta_started.append(True))
    updater.stateChanged.connect(lambda: reentries.append(updater.install_downloaded())
                                 if updater.snapshot.phase == "installing" else None)
    updater._on_check_finished(True, _manifest(), installed, "", False)
    assert page.install_btn.isEnabled() and page.install_btn.isVisible()
    assert page.install_btn.text() == "立即安装更新"
    page.install_btn.click()
    page.install_btn.click()
    assert not updater.install_downloaded()
    assert launches == [installed] and not delta_started and reentries and not any(reentries)

    if process is not None:
        qtbot.waitUntil(lambda: process.polls > 0)
        assert not updater.check_for_updates()
        process.exit_code = 0
        qtbot.waitUntil(lambda: page.check_btn.isEnabled(), timeout=3000)
        assert not updater.install_downloaded()
    assert updater.check_for_updates()
    qtbot.waitUntil(lambda: updater.snapshot.phase == "available")
    assert updater.snapshot.release.version == "3.11.0" and not delta_started


@pytest.mark.parametrize("missing", [True, False])
def test_ui_r19_full_launch_failure_allows_redownload(update_page, tmp_path, qtbot, missing):
    installed = tmp_path / "verified.exe"
    installed.write_bytes(b"MZ-first")
    retry = tmp_path / "retry.exe"
    retry.write_bytes(b"MZ-retry")
    launches = []

    def launch(path):
        launches.append(path)
        if path == installed:
            raise OSError("模拟安装启动失败")

    _, page, updater = update_page(installer_launcher=launch, downloader=lambda *_args, **_kwargs: retry)
    updater._on_check_finished(True, _manifest(), installed, "", False)
    if missing:
        installed.unlink()
    page.install_btn.click()
    assert updater.snapshot.phase == "error"
    assert ("文件不存在" if missing else "无法启动") in page.update_message.text()
    assert page.check_btn.isEnabled() and page.download_btn.isVisible() and page.download_btn.isEnabled()
    assert launches == ([] if missing else [installed])

    page.download_btn.click()
    qtbot.waitUntil(lambda: updater.snapshot.phase == "ready")
    assert page.install_btn.isEnabled()
    page.install_btn.click()
    assert launches == ([retry] if missing else [installed, retry])
    assert not updater.install_downloaded()


def test_ui_r19_delta_installer_emits_once_after_retry(update_page, tmp_path, monkeypatch, qtbot):
    stage = tmp_path / "delta-first"
    stage.mkdir()
    (stage / "apply_plan.json").write_text("{}", encoding="utf-8")
    install_dir = tmp_path / "app"
    plan = DeltaUpdatePlan("3.10.0", (), (), (), 0, 0, stage, install_dir, {})
    _, page, updater = update_page()
    # An empty delta exercises staging and plan generation without a network request.
    release = ReleaseManifest(version="3.10.0",
                              cas_objects_url_template="https://example.test/api/v1/update/objects/{sha256}")
    updater._on_check_finished(True, release, plan, "", False)
    updater._on_download_finished(True, stage, "", False)
    assert page.install_btn.text() == "立即应用增量更新并重启"
    launches = []
    delta_started = []
    updater.deltaApplyStarted.connect(lambda: delta_started.append(True))

    def launch(path, **kwargs):
        launches.append((path, kwargs))
        assert not updater.install_downloaded()
        if len(launches) == 1:
            raise OSError("模拟增量启动失败")

    monkeypatch.setattr(update_service, "launch_delta_apply_helper", launch)
    page.install_btn.click()
    assert updater.snapshot.phase == "error" and not delta_started
    page.download_btn.click()
    qtbot.waitUntil(lambda: updater.snapshot.phase == "ready")
    retry = updater.snapshot.downloaded_path
    assert retry != stage and (retry / "apply_plan.json").is_file()
    assert (stage / "apply_plan.json").read_text(encoding="utf-8") == "{}"
    assert updater.install_downloaded()
    assert not updater.install_downloaded()
    page.install_btn.click()
    assert delta_started == [True]
    assert launches == [(path, {
        "current_pid": os.getpid(),
        "relaunch_exe": install_dir / "DesktopCompanion.exe",
    }) for path in (stage, retry)]
