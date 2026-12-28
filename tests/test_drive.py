"""Offline tests for Google Drive folder selection, date subfolders, and UI progress bar."""

from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from vmix_youtube_uploader.config import Settings
from vmix_youtube_uploader.database import Database
from vmix_youtube_uploader.drive import (
    date_subfolder_name,
    find_or_create_folder,
    list_folders,
    upload_transcript_files,
)
from vmix_youtube_uploader.models import Snapshot, Status
from vmix_youtube_uploader.ui import DriveFolderDialog, QueueWindow, ReviewWindow, SettingsWindow
from vmix_youtube_uploader.youtube import DRIVE_SCOPE, SCOPES, has_drive_scope


class FakeRequest:
    def __init__(self, result):
        self._result = result

    def execute(self, num_retries=0):
        return self._result


class FakeFilesResource:
    def __init__(self, list_responses=None, create_responses=None, update_responses=None):
        self.list_responses = list(list_responses or [])
        self.create_responses = list(create_responses or [])
        self.update_responses = list(update_responses or [])
        self.list_calls = []
        self.create_calls = []
        self.update_calls = []

    def list(self, **kwargs):
        self.list_calls.append(kwargs)
        return FakeRequest(self.list_responses.pop(0) if self.list_responses else {"files": []})

    def create(self, **kwargs):
        self.create_calls.append(kwargs)
        return FakeRequest(self.create_responses.pop(0) if self.create_responses else {"id": "created-id"})

    def update(self, **kwargs):
        self.update_calls.append(kwargs)
        return FakeRequest(self.update_responses.pop(0) if self.update_responses else {"id": "updated-id"})


class FakeDriveApi:
    def __init__(self, files_resource):
        self._files = files_resource

    def files(self):
        return self._files


def test_date_subfolder_name_formats_yyyymmdd_transcripts():
    dt = datetime(2026, 12, 24, 19, 30, 0)
    assert date_subfolder_name(when=dt) == "20261224 Transcripts"


def test_oauth_scopes_include_drive_and_scope_helper():
    assert DRIVE_SCOPE in SCOPES
    assert has_drive_scope({"credentials": {"scopes": list(SCOPES)}}) is True
    assert has_drive_scope({"credentials": {"scopes": ["https://www.googleapis.com/auth/youtube.force-ssl"]}}) is False
    assert has_drive_scope(None) is False


def test_list_folders_and_query_escaping():
    files_res = FakeFilesResource(list_responses=[
        {"files": [{"id": "f1", "name": "Talk Transcripts"}, {"id": "f2", "name": "Archive"}]},
    ])
    folders = list_folders(FakeDriveApi(files_res), parent_id="root", query="Rich's Talks")
    assert folders == [{"id": "f1", "name": "Talk Transcripts"}, {"id": "f2", "name": "Archive"}]
    assert "Rich\\'s Talks" in files_res.list_calls[0]["q"]


def test_find_or_create_folder_reuses_existing_or_creates_new():
    # Existing folder reused.
    existing_res = FakeFilesResource(list_responses=[
        {"files": [{"id": "sub1", "name": "20261224 Transcripts", "webViewLink": "https://drive.google.com/drive/folders/sub1"}]},
    ])
    folder = find_or_create_folder(FakeDriveApi(existing_res), "root-folder", "20261224 Transcripts")
    assert folder["id"] == "sub1"
    assert existing_res.create_calls == []

    # Missing folder created.
    new_res = FakeFilesResource(
        list_responses=[{"files": []}],
        create_responses=[{"id": "sub2", "name": "20261224 Transcripts", "webViewLink": "https://drive.google.com/drive/folders/sub2"}],
    )
    created = find_or_create_folder(FakeDriveApi(new_res), "root-folder", "20261224 Transcripts")
    assert created["id"] == "sub2"
    assert new_res.create_calls[0]["body"]["parents"] == ["root-folder"]


def test_upload_transcript_files_creates_new_and_updates_existing_idempotently(tmp_path):
    txt = tmp_path / "talk.txt"
    srt = tmp_path / "talk.srt"
    jsn = tmp_path / "talk.words.json"
    txt.write_text("hello\n", encoding="utf-8")
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nhello\n", encoding="utf-8")
    jsn.write_text("{}", encoding="utf-8")

    # Subfolder exists; talk.txt already exists (should update), .srt and .words.json are new (should create).
    files_res = FakeFilesResource(
        list_responses=[
            {"files": [{"id": "sub1", "name": "20261224 Transcripts", "webViewLink": "https://drive.google.com/drive/folders/sub1"}]},
            {"files": [{"id": "existing-txt-id"}]},
            {"files": []},
            {"files": []},
        ],
        create_responses=[{"id": "srt-id"}, {"id": "json-id"}],
        update_responses=[{"id": "existing-txt-id"}],
    )
    outcome = upload_transcript_files(FakeDriveApi(files_res), "root1", "20261224 Transcripts", [txt, srt, jsn])
    assert outcome["folder_id"] == "sub1"
    assert outcome["uploaded"] == ["talk.txt", "talk.srt", "talk.words.json"]
    assert len(files_res.update_calls) == 1
    assert files_res.update_calls[0]["fileId"] == "existing-txt-id"
    assert len(files_res.create_calls) == 2


def test_database_pending_drive_uploads_both_orders_and_youtube_preserved_on_drive_error(tmp_path):
    db = Database(tmp_path / "queue.sqlite3")
    try:
        video = tmp_path / "talk.mp4"
        video.write_bytes(b"video")
        rec = db.observe(Snapshot.read(video), "desc")
        db.ready(rec.id, "fp1")
        version = (rec.identity, rec.size, rec.mtime_ns)

        # Case 1: Video uploaded first, transcription completes later -> becomes pending for Drive.
        job = db.approve_upload(rec.id, (rec.identity, rec.size, rec.mtime_ns, "fp1"), "Talk", "desc", "private", "ch1")
        db.upload_event("created", {"attempt_id": job.attempt_id, "recording_id": rec.id, "video_id": "vid1", "url": "https://youtu.be/vid1"})
        assert db.pending_drive_uploads() == []

        db.transcription_event("completed", {
            "recording_id": rec.id, "version": version,
            "txt": str(tmp_path / "talk.txt"),
            "srt": str(tmp_path / "talk.srt"),
            "json": str(tmp_path / "talk.words.json"),
        })
        assert [r.id for r in db.pending_drive_uploads()] == [rec.id]

        # Drive upload failure never invalidates YouTube upload status.
        db.drive_event("started", {"recording_id": rec.id})
        db.drive_event("failed", {"recording_id": rec.id, "error": "Drive folder not found"})
        after = db.get(rec.id)
        assert after.status == Status.UPLOADED
        assert after.youtube_id == "vid1"
        assert after.drive_status == "failed"
        assert after.drive_error == "Drive folder not found"
    finally:
        db.close()


def test_queue_and_review_windows_show_live_transcription_progress_bar(app, tmp_path):
    db = Database(tmp_path / "queue.sqlite3")
    try:
        video = tmp_path / "talk.mp4"
        video.write_bytes(b"video")
        rec = db.observe(Snapshot.read(video), "desc")
        db.ready(rec.id, "fp1")
        version = (rec.identity, rec.size, rec.mtime_ns)
        db.transcription_event("started", {"recording_id": rec.id, "version": version})
        db.transcription_event("progress", {"recording_id": rec.id, "version": version, "progress": 0.42})
        current = db.get(rec.id)

        queue_win = QueueWindow()
        review_win = ReviewWindow(current)
        try:
            queue_win.update_records([current])
            assert not queue_win.transcription_panel.isHidden()
            assert queue_win.transcription_bar.value() == 42
            assert queue_win.table.item(0, 6).text() == "Transcribing 42%"

            # Live progress signal updates both windows smoothly.
            queue_win.set_transcription_progress({"recording_id": rec.id, "status": "transcribing", "progress": 0.78})
            review_win.set_transcription_progress({"recording_id": rec.id, "status": "transcribing", "progress": 0.78})
            assert queue_win.transcription_bar.value() == 78
            assert review_win.transcription_bar.value() == 78
            assert not review_win.transcription_bar.isHidden()

            # Completion hides the progress bars.
            queue_win.set_transcription_progress({"recording_id": rec.id, "status": "completed", "progress": 1.0})
            review_win.set_transcription_progress({"recording_id": rec.id, "status": "completed", "progress": 1.0})
            assert queue_win.transcription_panel.isHidden()
            assert review_win.transcription_bar.isHidden()
        finally:
            queue_win.close()
            review_win.close()
    finally:
        db.close()


def test_settings_window_transcription_and_drive_controls(app):
    settings = Settings(
        transcription_enabled=True,
        transcription_delay_minutes=7,
        transcription_model="large-v3-turbo",
        transcription_language="en",
        drive_folder_id="drv123",
        drive_folder_name="Talk Transcripts",
    )
    win = SettingsWindow(settings)
    try:
        assert win.transcription_enabled.isChecked() is True
        assert win.transcription_delay.value() == 7
        assert win.transcription_model.currentText() == "large-v3-turbo"
        assert win.transcription_language.text() == "en"
        assert "Talk Transcripts" in win.drive_folder_label.text()
        assert "Talk Transcripts/" in win.drive_preview_label.text()
        assert "Transcripts" in win.drive_preview_label.text()

        # Connected without Drive scope prompts reconnect and disables Browse.
        win.set_youtube_state({"connected": True, "drive_connected": False, "imported": True, "busy": False})
        assert not win.drive_browse_button.isEnabled()
        assert "Reconnect" in win.drive_scope_notice.text()

        # Connected with Drive scope enables Browse.
        win.set_youtube_state({"connected": True, "drive_connected": True, "imported": True, "busy": False})
        assert win.drive_browse_button.isEnabled()

        value = win.settings_value()
        assert value.transcription_delay_minutes == 7
        assert value.drive_folder_id == "drv123"
        assert value.drive_folder_name == "Talk Transcripts"
    finally:
        win.close()


def test_drive_folder_dialog_selection(app):
    dialog = DriveFolderDialog()
    try:
        dialog.receive_folders({"folders": [{"id": "f1", "name": "Talk Transcripts"}]})
        assert dialog.list_widget.count() == 1
        dialog.list_widget.setCurrentRow(0)
        dialog.choose_folder()
        assert dialog.selected_folder == ("f1", "Talk Transcripts")
    finally:
        dialog.close()
