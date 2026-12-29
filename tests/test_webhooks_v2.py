"""Offline tests for webhook payload v2 and the concurrent Drive upload."""

import json
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from unittest.mock import Mock

from vmix_youtube_uploader import drive as drive_module
from vmix_youtube_uploader.config import WEBHOOK_EVENTS, Settings, WebhookEndpoint, save_settings
from vmix_youtube_uploader.database import Database
from vmix_youtube_uploader.drive import DriveService, DriveUploadJob, date_subfolder_name, upload_transcript_files
from vmix_youtube_uploader.models import Snapshot, Status
from vmix_youtube_uploader.transcription import outputs_for, write_outputs
from vmix_youtube_uploader.ui import SettingsWindow
from vmix_youtube_uploader.updater import active_jobs
from vmix_youtube_uploader.webhooks import Webhooks, drive_payload, recording_payload, transcription_payload
from vmix_youtube_uploader.worker import Worker
from vmix_youtube_uploader.youtube import SCOPES


SUMMARY = {"status": "completed", "language": "en", "model": "large-v3-turbo",
           "duration_seconds": 12.5, "word_count": 3, "has_speech": True}

DRIVE = {
    "folder_id": "folder1",
    "folder_name": "20261224 Transcripts",
    "folder_url": "https://drive.google.com/drive/folders/folder1",
    "files": {key: {"id": f"{key}-id", "name": f"talk.{key}", "url": f"https://drive.google.com/file/d/{key}-id/view"}
              for key in ("txt", "srt", "words")},
}


def make_record(db, tmp_path, name="talk.mp4"):
    video = tmp_path / name
    video.write_bytes(b"video")
    rec = db.observe(Snapshot.read(video), "desc")
    db.ready(rec.id, "fp")
    return db.get(rec.id)


def version(rec):
    return (rec.identity, rec.size, rec.mtime_ns)


def sidecars(rec, write=True):
    from pathlib import Path
    media = Path(rec.path)
    outs = outputs_for(media)
    if write:
        write_outputs(media, outs, [{"id": 1, "start": 0, "end": 1, "text": "secret words here",
                                     "words": [{"word": "secret"}] * 3}],
                      {"duration": 12.5, "language": "en", "model": "large-v3-turbo"})
    return {"txt": str(outs[".txt"]), "srt": str(outs[".srt"]), "json": str(outs[".words.json"])}


def transcribe(db, rec, summary=SUMMARY):
    base = {"recording_id": rec.id, "version": version(rec)}
    db.transcription_event("started", base)
    db.transcription_event("completed", {**base, **sidecars(rec), "summary": summary})


def approve(db, rec, start=True):
    job = db.approve_upload(rec.id, (*version(rec), rec.fingerprint), "Talk", "desc", "private", "ch1")
    if start:
        db.upload_event("started", {"attempt_id": job.attempt_id})
    return job


def make_worker(tmp_path):
    worker = Worker(tmp_path)
    worker.settings = Settings(webhooks=[WebhookEndpoint("https://example.com", list(WEBHOOK_EVENTS))],
                               drive_folder_id="root")
    worker.webhooks = Mock()
    worker.youtube_account = {"connected": True, "drive_connected": True}
    return worker


def events(worker):
    return [(call.args[1], call.args[2]) for call in worker.webhooks.enqueue.call_args_list]


def test_envelope_is_version_two(tmp_path):
    sender = Webhooks(tmp_path / "hooks.sqlite3", lambda _: None)
    endpoint = WebhookEndpoint("https://example.com", ["transcripts_uploaded", "transcription_completed"])
    sender.enqueue([endpoint], "transcription_completed", {})
    with closing(sqlite3.connect(sender.path)) as db:
        payload = json.loads(db.execute("SELECT payload FROM deliveries").fetchone()[0])
    assert set(payload) == {"id", "event", "version", "occurred_at", "data"}
    assert payload["version"] == 2


def test_new_events_are_settings_checkboxes(app):
    endpoint = WebhookEndpoint("https://example.com", ["transcription_completed", "transcripts_uploaded"])
    window = SettingsWindow(Settings(webhooks=[endpoint]))
    try:
        editor = window.webhook_editors[0]
        assert editor.events["transcription_completed"].isChecked()
        assert editor.events["transcripts_uploaded"].isChecked()
        assert editor.value() == endpoint
    finally:
        window.deleteLater()


def test_recording_payload_fields(database, tmp_path):
    rec = make_record(database, tmp_path)
    payload = recording_payload(rec)
    assert set(payload) == {"id", "filename", "size", "title", "source", "recorded_at",
                            "recording_date", "status", "youtube_id", "youtube_url"}
    when = datetime.fromisoformat(payload["recorded_at"])
    assert abs(when.timestamp() - rec.mtime_ns / 1e9) < 1e-3
    assert when.tzinfo is not None and when.utcoffset() == timezone.utc.utcoffset(None)
    assert date_subfolder_name(mtime_ns=rec.mtime_ns) == payload["recording_date"].replace("-", "") + " Transcripts"
    assert payload["status"] == "Ready for Review"
    assert payload["youtube_id"] is None and payload["youtube_url"] is None

    provisional = recording_payload(database.get(database.begin_vmix()))
    assert provisional["recorded_at"] is None and provisional["recording_date"] is None


def test_transcription_completed_fires_once_and_ignores_stale(database, tmp_path):
    rec = make_record(database, tmp_path)
    worker = make_worker(tmp_path)
    base = {"recording_id": rec.id, "version": version(rec)}
    worker._transcription_event(database, "started", base)
    done = {**base, **sidecars(rec), "summary": SUMMARY}
    worker._transcription_event(database, "completed", done)
    worker._transcription_event(database, "completed", done)
    assert events(worker) == [("transcription_completed", {
        "recording": recording_payload(database.get(rec.id)), "transcription": SUMMARY})]

    worker._transcription_event(database, "completed", {**done, "version": ("other", 1, 1)})
    assert len(events(worker)) == 1
    assert "secret" not in json.dumps(events(worker))


def test_legacy_transcription_metadata_comes_from_sidecar(database, tmp_path):
    rec = make_record(database, tmp_path)
    transcribe(database, rec, summary=None)
    assert transcription_payload(database.get(rec.id)) == SUMMARY


def test_drive_requires_explicit_approval(database, tmp_path):
    rec = make_record(database, tmp_path)
    transcribe(database, rec)
    assert database.pending_drive_uploads() == []
    database.review_action(rec.id, (*version(rec), rec.fingerprint), "skip", "Talk", "desc", "private")
    assert database.pending_drive_uploads() == []

    other = make_record(database, tmp_path, "other.mp4")
    transcribe(database, other)
    job = approve(database, other, start=False)
    assert [r.id for r in database.pending_drive_uploads()] == [other.id]
    database.upload_event("started", {"attempt_id": job.attempt_id})
    assert [r.id for r in database.pending_drive_uploads()] == [other.id]


def test_drive_dispatch_while_youtube_is_uploading(database, tmp_path):
    rec = make_record(database, tmp_path)
    job = approve(database, rec)
    worker = make_worker(tmp_path)
    worker.youtube_busy = True
    service = Mock()
    worker._dispatch_drive_upload(database, worker.settings, service)
    service.submit.assert_not_called()

    transcribe(database, rec)  # Finishes during the YouTube upload.
    worker._dispatch_drive_upload(database, worker.settings, service)
    worker._dispatch_drive_upload(database, worker.settings, service)
    assert service.submit.call_count == 1
    sent = service.submit.call_args.args[0]
    assert sent.recording_id == rec.id and sent.version == version(rec)
    assert database.get(rec.id).status == Status.UPLOADING

    done = {"recording_id": rec.id, "version": version(rec), **DRIVE}
    worker._youtube_event(database, "drive_done", done)
    worker._youtube_event(database, "drive_done", done)
    assert not worker.drive_busy and worker.youtube_busy
    assert events(worker) == [("transcripts_uploaded", {
        "recording": recording_payload(database.get(rec.id)), "transcription": SUMMARY, "drive": DRIVE})]

    worker._youtube_event(database, "created", {"attempt_id": job.attempt_id, "recording_id": rec.id,
                                                "video_id": "vid", "url": "https://youtu.be/vid"})
    name, data = events(worker)[-1]
    assert name == "upload_finished"
    assert data["youtube_id"] == "vid" and data["youtube_url"] == "https://youtu.be/vid"
    assert data["recording"]["youtube_id"] == "vid" and data["recording"]["status"] == "Uploaded"
    assert data["drive"] == DRIVE


def test_upload_finished_before_drive_has_null_drive(database, tmp_path):
    rec = make_record(database, tmp_path)
    transcribe(database, rec)
    job = approve(database, rec)
    worker = make_worker(tmp_path)
    service = Mock()
    worker._dispatch_drive_upload(database, worker.settings, service)
    worker._youtube_event(database, "created", {"attempt_id": job.attempt_id, "recording_id": rec.id,
                                                "video_id": "vid", "url": "https://youtu.be/vid"})
    assert events(worker)[-1][1]["drive"] is None
    worker._youtube_event(database, "drive_done", {"recording_id": rec.id, "version": version(rec), **DRIVE})
    name, data = events(worker)[-1]
    assert name == "transcripts_uploaded" and data["recording"]["youtube_id"] == "vid"


def test_drive_failure_leaves_youtube_upload_running(database, tmp_path):
    rec = make_record(database, tmp_path)
    transcribe(database, rec)
    approve(database, rec)
    worker = make_worker(tmp_path)
    worker._dispatch_drive_upload(database, worker.settings, Mock())
    worker._youtube_event(database, "drive_failed", {"recording_id": rec.id, "version": version(rec), "error": "Nope"})
    after = database.get(rec.id)
    assert after.status == Status.UPLOADING and after.approved and after.drive_status == "failed"
    name, data = events(worker)[-1]
    assert name == "error" and data["operation"] == "drive_upload" and data["message"] == "Nope"


def test_changed_file_drops_drive_ids_and_stale_drive_result(database, tmp_path):
    from pathlib import Path
    rec = make_record(database, tmp_path)
    transcribe(database, rec)
    approve(database, rec)
    database.drive_event("started", {"recording_id": rec.id})
    database.drive_event("uploaded", {"recording_id": rec.id, **DRIVE})
    assert drive_payload(database.get(rec.id)) == DRIVE
    Path(rec.path).write_bytes(b"different video")
    changed = database.observe(Snapshot.read(Path(rec.path)), "desc")
    assert changed.drive_folder_id is None and changed.drive_files is None and changed.transcription_meta is None
    assert not database.drive_event("uploaded", {"recording_id": rec.id, "version": version(rec), **DRIVE})


def test_retranscription_waits_for_drive_and_clears_ids(database, tmp_path):
    rec = make_record(database, tmp_path)
    transcribe(database, rec)
    approve(database, rec)
    database.drive_event("started", {"recording_id": rec.id})
    database.schedule_transcription(rec.id, "2000-01-01T00:00:00+00:00", force=True)
    assert database.due_transcriptions("2001-01-01") == []
    assert database.drive_event("uploaded", {"recording_id": rec.id, **DRIVE})
    assert [r.id for r in database.due_transcriptions("2001-01-01")] == [rec.id]
    assert database.pending_drive_uploads() == []
    database.transcription_event("started", {"recording_id": rec.id, "version": version(rec)})
    after = database.get(rec.id)
    assert after.drive_status == "none" and after.drive_folder_id is None and after.drive_files is None

    database.transcription_event("completed", {"recording_id": rec.id, "version": version(rec),
                                               **sidecars(rec), "summary": SUMMARY})
    database.drive_event("started", {"recording_id": rec.id})
    database.drive_event("uploaded", {"recording_id": rec.id, **DRIVE})
    database.schedule_transcription(rec.id, "2000-01-01T00:00:00+00:00", force=True)
    assert database.get(rec.id).drive_files is None


def test_version_four_migrates_to_five(tmp_path):
    path = tmp_path / "queue.sqlite3"
    db = Database(path)
    rec = make_record(db, tmp_path)
    db.close()
    with sqlite3.connect(path) as conn:
        for col in ("drive_folder_id", "drive_folder_name", "drive_files", "transcription_meta"):
            conn.execute(f"ALTER TABLE recordings DROP COLUMN {col}")
        conn.execute("UPDATE recordings SET drive_status='uploaded', drive_folder_url='https://drive/x'")
        conn.execute("PRAGMA user_version=4")
    db = Database(path)
    try:
        assert db.connection.execute("PRAGMA user_version").fetchone()[0] == 5
        migrated = db.get(rec.id)
        assert migrated.path == rec.path and migrated.drive_folder_url == "https://drive/x"
        assert migrated.drive_folder_id is None and drive_payload(migrated) is None
    finally:
        db.close()


def test_updater_waits_for_drive_worker():
    worker = Mock(youtube_busy=False, transcription_busy=False, drive_busy=True)
    assert active_jobs(worker, []) == ["a Google Drive upload"]


class StubDrive:
    def __init__(self):
        self.counter = 0
        self.closed = False

    def files(self):
        return self

    def _req(self, value):
        request = Mock()
        request.execute.return_value = value
        return request

    def list(self, **_):
        return self._req({"files": []})

    def create(self, body, **_):
        self.counter += 1
        return self._req({"id": f"id{self.counter}", "name": body["name"]})

    def update(self, fileId, **_):
        return self._req({"id": fileId})

    def close(self):
        self.closed = True


def test_drive_service_reports_ids_without_credentials(database, tmp_path, monkeypatch):
    rec = make_record(database, tmp_path)
    files = tuple(sidecars(rec).values())
    api = StubDrive()
    monkeypatch.setattr(drive_module, "drive_api", lambda _: api)
    account = {"credentials": {"refresh_token": "SECRET-R", "client_id": "id", "client_secret": "SECRET-C",
                               "token_uri": "https://oauth2.googleapis.com/token", "scopes": list(SCOPES)}}
    received = []
    done = threading.Event()

    def emit(kind, data):
        received.append((kind, data))
        done.set()

    service = DriveService(lambda: account, emit)
    service.start()
    try:
        service.submit(DriveUploadJob(rec.id, "root", "20261224 Transcripts", files, version(rec)))
        assert done.wait(5)
    finally:
        service.stopping.set()
        service.join(5)
    kind, data = received[0]
    assert kind == "drive_done"
    assert data["folder_id"] == "id1"
    assert set(data["files"]) == {"txt", "srt", "words"}
    assert data["files"]["words"]["id"] == "id4" and data["files"]["words"]["name"] == "talk.words.json"
    assert "SECRET" not in repr(received)


def test_drive_service_failure_and_missing_files(database, tmp_path, monkeypatch):
    rec = make_record(database, tmp_path)
    files = tuple(sidecars(rec, write=False).values())
    monkeypatch.setattr(drive_module, "drive_api", Mock(side_effect=AssertionError("no network")))
    account = {"credentials": {"scopes": list(SCOPES)}}
    received = []
    done = threading.Event()
    service = DriveService(lambda: account, lambda kind, data: (received.append((kind, data)), done.set()))
    service.start()
    try:
        service.submit(DriveUploadJob(rec.id, "root", "x", files))
        assert done.wait(5)
    finally:
        service.stopping.set()
        service.join(5)
    assert received[0][0] == "drive_failed" and "not found" in received[0][1]["error"]


def test_existing_file_update_keeps_id(database, tmp_path):
    rec = make_record(database, tmp_path)
    txt = sidecars(rec)["txt"]
    api = StubDrive()
    responses = iter([{"files": [{"id": "f", "name": "n"}]}, {"files": [{"id": "old"}]}])
    api.list = lambda **_: api._req(next(responses))
    outcome = upload_transcript_files(api, "root", "n", [txt])
    assert outcome["files"]["txt"] == {"id": "old", "name": "talk.txt", "url": "https://drive.google.com/file/d/old/view"}


def test_worker_uploads_drive_concurrently_with_youtube(app, tmp_path, monkeypatch):
    import vmix_youtube_uploader.worker as worker_module
    from vmix_youtube_uploader import youtube_service
    from vmix_youtube_uploader.manual import ManualQueue

    account = {"profile": {"channel_id": "ch1", "channel_name": "Channel"},
               "credentials": {"refresh_token": "fake", "client_id": "fake", "client_secret": "fake",
                               "scopes": list(SCOPES)}}
    store = Mock()
    store.get.side_effect = lambda key: account if key == "account" else {"installed": {}}
    monkeypatch.setattr(youtube_service, "CredentialStore", lambda _: store)
    monkeypatch.setattr(youtube_service, "youtube_api", lambda _: Mock())
    release = threading.Event()

    def slow_upload(api, job, stopping, emit):
        while not release.is_set() and not stopping.is_set():
            time.sleep(0.02)
        outcome = {"attempt_id": job.attempt_id, "recording_id": job.recording_id,
                   "video_id": "vid", "url": "https://youtu.be/vid", "warning": ""}
        emit("created", outcome)
        return outcome

    monkeypatch.setattr(youtube_service, "upload_video", slow_upload)
    monkeypatch.setattr(drive_module, "drive_api", lambda _: StubDrive())
    delivery = Mock()
    monkeypatch.setattr(worker_module, "Webhooks", lambda *_: delivery)

    data_dir = tmp_path / "data"
    save_settings(data_dir / "settings.json", Settings(
        vmix_enabled=False, notifications=False, transcription_enabled=False, drive_folder_id="root",
        webhooks=[WebhookEndpoint("http://localhost/hook", list(WEBHOOK_EVENTS))]))
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"A test recording")
    db = Database(data_dir / "queue.sqlite3")
    record_id = ManualQueue(db).add(str(video), "desc")
    rec = db.get(record_id)
    transcribe(db, rec)
    db.close()

    records, accounts, errors = {}, [], []
    worker = Worker(data_dir)
    worker.records_changed.connect(lambda values: records.update({r.id: r for r in values}))
    worker.youtube_state.connect(accounts.append)
    worker.error.connect(errors.append)

    def wait_for(condition):
        deadline = time.monotonic() + 10
        while not condition() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.02)
        assert condition(), errors

    worker.start()
    try:
        wait_for(lambda: accounts and accounts[-1].get("drive_connected") and record_id in records
                 and records[record_id].status == Status.READY and records[record_id].available)
        current = records[record_id]
        assert current.drive_status == "none"
        worker.submit("upload", (record_id, (*version(current), current.fingerprint),
                                 "Clip", "desc", "private", "ch1", "", False))
        wait_for(lambda: records[record_id].drive_status == "uploaded")
        assert records[record_id].status == Status.UPLOADING
        assert worker.youtube_busy
        release.set()
        wait_for(lambda: records[record_id].status == Status.UPLOADED)
    finally:
        release.set()
        worker.stop()
        assert worker.wait(10000)
        app.processEvents()
        worker.deleteLater()
    names = [call.args[1] for call in delivery.enqueue.call_args_list]
    assert names == ["upload_started", "transcripts_uploaded", "upload_finished"]
    finished = delivery.enqueue.call_args_list[-1].args[2]
    assert finished["drive"]["files"]["srt"]["name"] == "clip.srt"
