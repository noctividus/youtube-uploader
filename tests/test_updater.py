"""Offline tests for the GitHub Releases auto-updater."""

import hashlib
import os
import threading
from pathlib import Path

import pytest

from vmix_youtube_uploader import updater
from vmix_youtube_uploader.models import Recording, Status
from vmix_youtube_uploader.updater import (
    ReleaseAsset, ReleaseInfo, UpdateError, UpdateState, active_jobs, check_latest_release,
    compare_versions, is_newer, parse_release, parse_sha256sums, verify_download,
    write_install_helper,
)


class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None, text="", content=b""):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.text = text
        self._content = content

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(str(self.status_code))

    def iter_content(self, size):
        for i in range(0, len(self._content), size):
            yield self._content[i:i + size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, headers=None, timeout=None, stream=False):
        self.calls.append((url, dict(headers or {})))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def release_payload(tag="v0.4.0", **overrides):
    version = tag.lstrip("v")
    payload = {
        "tag_name": tag, "name": f"vMix YouTube Uploader {version}", "draft": False, "prerelease": False,
        "body": "## Changes\n- Faster uploads\n- **Bold** fix", "html_url": f"https://github.com/noctividus/youtube-uploader/releases/tag/{tag}",
        "published_at": "2026-12-29T00:00:00Z",
        "assets": [
            {"name": f"vMixYouTubeUploader-{version}-windows-x64-setup.exe",
             "browser_download_url": f"https://github.com/x/setup-{version}.exe", "size": 1234},
            {"name": "SHA256SUMS.txt", "browser_download_url": "https://github.com/x/SHA256SUMS.txt", "size": 200},
        ],
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize("left,right,expected", [
    ("0.4.0", "0.3.0", 1),
    ("v0.3.0", "0.3.0", 0),
    ("0.3", "0.3.0", 0),
    ("0.10.0", "0.9.9", 1),
    ("1.0.0", "0.99.99", 1),
    ("0.3.1", "0.3.0", 1),
    ("0.3.0-rc1", "0.3.0", -1),
    ("0.3.0-rc2", "0.3.0-rc1", 1),
    ("0.3.0+build5", "0.3.0", 0),
])
def test_version_compare(left, right, expected):
    assert compare_versions(left, right) == expected


def test_is_newer_rejects_invalid_and_equal():
    assert is_newer("v0.4.0", "0.3.0")
    assert not is_newer("0.3.0", "0.3.0")
    assert not is_newer("0.2.0", "0.3.0")
    assert not is_newer("not-a-version", "0.3.0")


def test_latest_release_parsing_detects_update():
    session = FakeSession([FakeResponse(200, release_payload(), {"ETag": '"abc"'})])
    result = check_latest_release("0.3.0", session=session)
    assert result.status == "update_available"
    assert result.release.version == "0.4.0"
    assert result.release.setup.name == "vMixYouTubeUploader-0.4.0-windows-x64-setup.exe"
    assert result.release.checksums.name == "SHA256SUMS.txt"
    assert result.etag == '"abc"'
    headers = session.calls[0][1]
    assert headers["User-Agent"].startswith("vMixYouTubeUploader/0.3.0")


@pytest.mark.parametrize("overrides", [{"draft": True}, {"prerelease": True}, {"tag_name": "nightly"}])
def test_drafts_prereleases_and_bad_tags_ignored(overrides):
    assert parse_release(release_payload(**overrides)) is None
    session = FakeSession([FakeResponse(200, release_payload(**overrides))])
    assert check_latest_release("0.3.0", session=session).status == "no_release"


def test_up_to_date_and_older_release():
    session = FakeSession([FakeResponse(200, release_payload("v0.3.0"))])
    assert check_latest_release("0.3.0", session=session).status == "up_to_date"


def test_skip_version_suppresses_automatic_but_not_manual():
    session = FakeSession([FakeResponse(200, release_payload("v0.4.0"))])
    assert check_latest_release("0.3.0", skipped_version="0.4.0", session=session).status == "skipped"
    session = FakeSession([FakeResponse(200, release_payload("v0.4.0"))])
    assert check_latest_release("0.3.0", skipped_version="0.4.0", manual=True, session=session).status == "update_available"
    # A newer release than the skipped one is offered again.
    session = FakeSession([FakeResponse(200, release_payload("v0.5.0"))])
    assert check_latest_release("0.3.0", skipped_version="0.4.0", session=session).status == "update_available"


def test_etag_not_modified_and_rate_limit():
    session = FakeSession([FakeResponse(304, headers={"ETag": '"abc"'})])
    result = check_latest_release("0.3.0", etag='"abc"', session=session)
    assert result.status == "not_modified"
    assert session.calls[0][1]["If-None-Match"] == '"abc"'
    session = FakeSession([FakeResponse(403, headers={"X-RateLimit-Remaining": "0"}, text="API rate limit exceeded")])
    assert check_latest_release("0.3.0", session=session).status == "rate_limited"
    session = FakeSession([FakeResponse(429)])
    assert check_latest_release("0.3.0", session=session).status == "rate_limited"
    import requests
    session = FakeSession([requests.ConnectionError("offline")])
    result = check_latest_release("0.3.0", session=session)
    assert result.status == "error" and not result.ok


def test_checksum_file_parsing():
    text = (
        "AAAA" + "a" * 60 + "  vMixYouTubeUploader-0.4.0-windows-x64-setup.exe\n"
        + "b" * 64 + " *other-file.exe\r\n"
        + "not a checksum line\n"
        + "c" * 64 + "  dist/SHA-extra.txt\n"
    )
    sums = parse_sha256sums(text)
    assert sums["vMixYouTubeUploader-0.4.0-windows-x64-setup.exe"] == "aaaa" + "a" * 60
    assert sums["other-file.exe"] == "b" * 64
    assert sums["SHA-extra.txt"] == "c" * 64
    assert len(sums) == 3


def test_sha_mismatch_refuses_and_deletes(tmp_path):
    target = tmp_path / "setup.exe"
    target.write_bytes(b"installer bytes")
    good = hashlib.sha256(b"installer bytes").hexdigest()
    verify_download(target, good.upper())
    assert target.exists()
    with pytest.raises(UpdateError, match="SHA-256"):
        verify_download(target, "0" * 64)
    assert not target.exists()


def test_download_resumes_partial_file(tmp_path):
    data = b"0123456789" * 100
    destination = tmp_path / "setup.exe"
    partial = tmp_path / "setup.exe.part"
    partial.write_bytes(data[:300])
    asset = ReleaseAsset("setup.exe", "https://github.com/x/setup.exe", len(data))
    session = FakeSession([FakeResponse(206, content=data[300:])])
    updater.download_asset(asset, destination, session=session)
    assert destination.read_bytes() == data
    assert session.calls[0][1]["Range"] == "bytes=300-"
    assert not partial.exists()


def test_download_restarts_when_server_ignores_range(tmp_path):
    data = b"abcdef" * 50
    destination = tmp_path / "setup.exe"
    (tmp_path / "setup.exe.part").write_bytes(b"zzz")
    asset = ReleaseAsset("setup.exe", "https://github.com/x/setup.exe", len(data))
    updater.download_asset(asset, destination, session=FakeSession([FakeResponse(200, content=data)]))
    assert destination.read_bytes() == data


def test_download_cancel_keeps_partial_for_resume(tmp_path):
    data = b"x" * (updater.CHUNK_SIZE * 3)
    destination = tmp_path / "setup.exe"
    cancelled = threading.Event()
    asset = ReleaseAsset("setup.exe", "https://github.com/x/setup.exe", len(data))

    def progress(done, total):
        if done > 0:
            cancelled.set()

    with pytest.raises(updater.UpdateCancelled):
        updater.download_asset(asset, destination, progress=progress, cancelled=cancelled,
                               session=FakeSession([FakeResponse(200, content=data)]))
    assert not destination.exists()
    assert (tmp_path / "setup.exe.part").exists()


def test_setup_only_checksum_lookup():
    release = parse_release(release_payload())
    session = FakeSession([FakeResponse(200, text="a" * 64 + "  " + release.setup.name + "\r\n")])
    assert updater.fetch_expected_checksum(release, session=session, asset_name=release.setup.name) == "a" * 64
    assert session.calls[0][0] == release.checksums.url


def test_download_verify_and_install_setup_only_release(app, tmp_path, monkeypatch):
    import time
    from dataclasses import replace

    data = b"verified installer"
    release = parse_release(release_payload())
    release = replace(release, setup=replace(release.setup, size=len(data)))
    sums = hashlib.sha256(data).hexdigest() + "  " + release.setup.name + "\n"

    class Session:
        def get(self, url, **kwargs):
            if url == release.checksums.url:
                return FakeResponse(200, text=sums)
            assert url == release.setup.url
            return FakeResponse(200, content=data)

    session = Session()
    fetch, download = updater.fetch_expected_checksum, updater.download_asset
    monkeypatch.setattr(updater, "fetch_expected_checksum",
                        lambda rel, asset_name="": fetch(rel, session=session, asset_name=asset_name))
    monkeypatch.setattr(updater, "download_asset",
                        lambda asset, dest, **kw: download(asset, dest, session=session, **kw))
    launched = []
    monkeypatch.setattr(updater, "launch_install_helper", lambda helper: launched.append(helper))
    manager = updater.UpdateManager(tmp_path, auto_enabled=lambda: True, jobs=lambda: [],
                                    can_install=True, current_version="0.3.0")
    manager.show_dialog(release)
    manager.dialog.primary_button.click()
    deadline = time.monotonic() + 5
    while manager.downloading and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()
    assert manager.installing and launched
    assert (tmp_path / "updates" / "0.4.0" / release.setup.name).read_bytes() == data
    manager.stop()


def _record(**overrides):
    base = dict(
        id=1, path=r"C:\rec\talk.mp4", identity="x", size=1, mtime_ns=1, detected_at="", completed_at=None,
        status=Status.READY, title="", description="", privacy="private", deferred=False, hidden=False,
        available=True, approved=False, bytes_uploaded=0, youtube_id=None, youtube_url=None, error=None,
        retry_count=0, fingerprint=None, created_at="", updated_at="",
    )
    base.update(overrides)
    return Recording(**base)


class FakeWorker:
    def __init__(self, youtube=False, transcription=False):
        self.youtube_busy = youtube
        self.transcription_busy = transcription


def test_deferral_while_jobs_active():
    assert active_jobs(FakeWorker(), [_record()]) == []
    assert active_jobs(FakeWorker(youtube=True), [])
    assert active_jobs(FakeWorker(transcription=True), [])
    assert active_jobs(FakeWorker(), [_record(status=Status.UPLOADING)])
    assert active_jobs(FakeWorker(), [_record(status=Status.APPROVED)])
    assert active_jobs(FakeWorker(), [_record(transcription_status="transcribing")])
    assert active_jobs(FakeWorker(), [_record(drive_status="uploading")])
    assert active_jobs(FakeWorker(), [_record(status=Status.UPLOADED, transcription_status="completed")]) == []


def test_state_roundtrip_and_corrupt_file(tmp_path):
    path = tmp_path / "updates.json"
    state = UpdateState(etag='"e"', last_checked="2026-12-28T00:00:00+00:00", skipped_version="0.4.0")
    state.save(path)
    assert UpdateState.load(path) == state
    path.write_text("{broken", encoding="utf-8")
    assert UpdateState.load(path) == UpdateState()


def test_install_helper_waits_for_pid_and_relaunches(tmp_path):
    helper = write_install_helper(tmp_path / "setup.exe", tmp_path / "app.exe", 4321, tmp_path)
    text = helper.read_text(encoding="mbcs" if os.name == "nt" else "utf-8")
    assert "set \"PID=4321\"" in text
    assert "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS" in text
    assert "/RELAUNCH=1" in text
    assert text.index(":wait") < text.index("setup.exe")


def test_fake_version_env_override(monkeypatch):
    monkeypatch.setenv(updater.FAKE_VERSION_ENV, "0.2.0")
    assert updater.installed_version() == "0.2.0"
    monkeypatch.setenv(updater.FAKE_VERSION_ENV, "garbage")
    assert updater.installed_version() != "garbage"


def _release():
    return parse_release(release_payload("v0.4.0"))


def test_update_dialog_renders_offscreen(app, tmp_path):
    from vmix_youtube_uploader.theme import apply_theme
    from vmix_youtube_uploader.updater import BusyJobsDialog, UpdateDialog

    apply_theme(app)
    dialog = UpdateDialog(_release(), "0.3.0", can_install=True)
    dialog.show()
    app.processEvents()
    assert dialog.primary_button.text() == "Update now"
    assert dialog.primary_button.property("variant") == "primary"
    assert dialog.later_button.text() == "Later"
    assert dialog.skip_button.text() == "Skip this version"
    assert "0.4.0" in dialog.windowTitle() or "0.4.0" in dialog.summary.text()
    assert "Faster uploads" in dialog.notes.toPlainText()
    dialog.set_downloading(True)
    dialog.set_progress(512, 1024)
    assert "50.0%" in dialog.progress_label.text()
    shot = tmp_path / "update-dialog.png"
    dialog.set_downloading(False)
    assert dialog.grab().save(str(shot))
    dialog.close()

    busy = BusyJobsDialog(["upload of talk.mp4"])
    assert busy.wait.text() == "Install when finished"
    busy.close()


def test_manager_skip_and_manual_prompt(app, tmp_path, monkeypatch):
    from vmix_youtube_uploader.updater import UpdateDialog, UpdateManager

    manager = UpdateManager(tmp_path, auto_enabled=lambda: True, jobs=lambda: [], can_install=True,
                            current_version="0.3.0")
    shown = []
    monkeypatch.setattr(manager, "show_dialog", lambda release: shown.append(release.version))
    result = updater.CheckResult("update_available", "0.3.0", _release())
    manager._check_done(result, False)
    assert shown == ["0.4.0"]
    assert UpdateState.load(tmp_path / "updates.json").last_checked

    dialog = UpdateDialog(_release(), "0.3.0", can_install=True)
    manager.dialog = dialog
    dialog.choice = UpdateDialog.SKIP
    manager._dialog_finished(dialog)
    assert UpdateState.load(tmp_path / "updates.json").skipped_version == "0.4.0"


def test_manager_defers_install_until_jobs_finish(app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QDialog
    from vmix_youtube_uploader import updater as module

    jobs = ["upload of talk.mp4"]
    manager = module.UpdateManager(tmp_path, auto_enabled=lambda: True, jobs=lambda: list(jobs), can_install=True,
                                   current_version="0.3.0")
    installer = tmp_path / "setup.exe"
    installer.write_bytes(b"x")
    launched = []
    monkeypatch.setattr(module, "launch_install_helper", lambda helper: launched.append(helper))
    monkeypatch.setattr(module.BusyJobsDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    installs = []
    manager.install_requested.connect(lambda: installs.append(True))
    manager.ready_installer = (_release(), installer)
    manager._after_download_ready(_release(), installer)
    assert manager.waiting_for_jobs and not launched
    manager._check_waiting_jobs()
    assert not launched
    jobs.clear()
    manager._check_waiting_jobs()
    assert launched and installs == [True]


def test_settings_auto_check_updates_roundtrip(tmp_path):
    from vmix_youtube_uploader.config import Settings, load_settings, save_settings
    assert Settings().auto_check_updates is True
    save_settings(tmp_path / "settings.json", Settings(auto_check_updates=False))
    assert load_settings(tmp_path / "settings.json").auto_check_updates is False
    (tmp_path / "old.json").write_text('{"notifications": true}', encoding="utf-8")
    assert load_settings(tmp_path / "old.json").auto_check_updates is True
    with pytest.raises(ValueError):
        Settings(auto_check_updates="yes").validate()


@pytest.mark.parametrize("frozen", [True, False])
def test_install_enabled_only_in_packaged_app(app, tmp_path, monkeypatch, frozen):
    monkeypatch.setattr(updater.sys, "frozen", frozen, raising=False)
    manager = updater.UpdateManager(tmp_path, auto_enabled=lambda: True, jobs=lambda: [],
                                    current_version="0.3.0")
    launched = []
    monkeypatch.setattr(updater, "launch_install_helper", lambda helper: launched.append(helper))
    downloads = []
    if not frozen:
        monkeypatch.setattr(updater, "fetch_expected_checksum", lambda *a, **k: downloads.append(True))
    manager.show_dialog(_release())
    dialog = manager.dialog
    assert manager.can_install is frozen
    assert dialog.primary_button.text() == "Update now"
    assert dialog.primary_button.isEnabled() is frozen
    assert "installer" in dialog.summary.text()
    if not frozen:
        assert dialog.notice.text() == updater.SOURCE_RUN_MESSAGE
        manager._start_download(_release(), updater.UpdateDialog.UPDATE)
        installer = tmp_path / "setup.exe"
        installer.write_bytes(b"x")
        manager._install(_release(), installer)
        assert not manager.downloading and not downloads and not launched
    dialog.close()
    manager.stop()


@pytest.mark.parametrize("missing", ["setup", "checksums"])
def test_missing_release_asset_shows_error(app, tmp_path, missing):
    from dataclasses import replace

    manager = updater.UpdateManager(tmp_path, auto_enabled=lambda: True, jobs=lambda: [],
                                    can_install=True, current_version="0.3.0")
    release = replace(_release(), **{missing: None})
    manager.show_dialog(release)
    dialog = manager.dialog
    dialog.primary_button.click()
    assert not manager.downloading
    assert "Nothing was installed." in dialog.progress_label.text()
    dialog.close()
    manager.stop()
