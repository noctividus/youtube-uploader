"""Google Drive folder browsing and transcript sidecar uploads."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import logging
import queue
import threading
from pathlib import Path

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload
from google_auth_httplib2 import AuthorizedHttp
import httplib2

log = logging.getLogger(__name__)

FOLDER_MIME = "application/vnd.google-apps.folder"
MIME_TYPES = {
    ".txt": "text/plain",
    ".srt": "application/x-subrip",
    ".json": "application/json",
}


@dataclass(frozen=True)
class DriveUploadJob:
    recording_id: int
    root_folder_id: str
    subfolder_name: str
    files: tuple[str, ...]
    version: tuple[str, int, int] | None = None


class DriveUploadCancelled(RuntimeError):
    pass


def file_key(path: Path) -> str:
    name = path.name.lower()
    if name.endswith(".words.json") or name.endswith(".json"):
        return "words"
    return path.suffix.lower().lstrip(".")


def drive_api(credentials):
    http = AuthorizedHttp(credentials, http=httplib2.Http(timeout=60))
    return build("drive", "v3", http=http, cache_discovery=False, static_discovery=True)


def _escape_query(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def date_subfolder_name(mtime_ns: int | None = None, when: datetime | None = None) -> str:
    """Format '<YYYYMMDD> Transcripts' using the recording's local date."""
    if mtime_ns:
        dt = datetime.fromtimestamp(mtime_ns / 1_000_000_000).astimezone()
    elif when is not None:
        dt = when.astimezone() if when.tzinfo else when
    else:
        dt = datetime.now().astimezone()
    return f"{dt.strftime('%Y%m%d')} Transcripts"


def list_folders(api, parent_id: str = "root", query: str = "") -> list[dict[str, str]]:
    """List non-trashed Drive folders inside parent_id (or matching a search query)."""
    clauses = [f"mimeType = '{FOLDER_MIME}'", "trashed = false"]
    search = query.strip()
    if search:
        clauses.append(f"name contains '{_escape_query(search)}'")
    else:
        parent = parent_id.strip() or "root"
        clauses.append(f"'{_escape_query(parent)}' in parents")
    q = " and ".join(clauses)
    folders: list[dict[str, str]] = []
    page_token = None
    while True:
        response = api.files().list(
            q=q,
            spaces="drive",
            fields="nextPageToken, files(id, name)",
            orderBy="name_natural",
            pageSize=100,
            pageToken=page_token,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute(num_retries=1)
        for item in response.get("files") or []:
            fid = item.get("id")
            name = item.get("name")
            if fid and name:
                folders.append({"id": fid, "name": name})
        page_token = response.get("nextPageToken")
        if not page_token or len(folders) >= 500:
            break
    return folders


def find_or_create_folder(api, parent_id: str, name: str) -> dict[str, str]:
    """Find an existing non-trashed subfolder with exact name under parent_id, or create it."""
    q = (
        f"mimeType = '{FOLDER_MIME}' and trashed = false "
        f"and name = '{_escape_query(name)}' "
        f"and '{_escape_query(parent_id)}' in parents"
    )
    existing = api.files().list(
        q=q,
        spaces="drive",
        fields="files(id, name, webViewLink)",
        pageSize=5,
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute(num_retries=1)
    files = existing.get("files") or []
    if files:
        folder = files[0]
        folder_id = folder["id"]
        return {
            "id": folder_id,
            "name": folder.get("name", name),
            "url": folder.get("webViewLink") or f"https://drive.google.com/drive/folders/{folder_id}",
        }
    created = api.files().create(
        body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
        fields="id, name, webViewLink",
        supportsAllDrives=True,
    ).execute(num_retries=1)
    folder_id = created["id"]
    return {
        "id": folder_id,
        "name": created.get("name", name),
        "url": created.get("webViewLink") or f"https://drive.google.com/drive/folders/{folder_id}",
    }


def _find_existing_file(api, parent_id: str, filename: str) -> str | None:
    q = (
        f"trashed = false and name = '{_escape_query(filename)}' "
        f"and '{_escape_query(parent_id)}' in parents"
    )
    response = api.files().list(
        q=q,
        spaces="drive",
        fields="files(id)",
        pageSize=1,
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute(num_retries=1)
    files = response.get("files") or []
    return files[0]["id"] if files else None


def upload_transcript_files(
    api,
    root_folder_id: str,
    subfolder_name: str,
    files: list[Path] | tuple[Path, ...],
    stopping: threading.Event | None = None,
) -> dict:
    """Upload transcript sidecar files into <root_folder_id>/<subfolder_name>/ idempotently."""
    existing_paths = [Path(p) for p in files if p and Path(p).is_file()]
    if not existing_paths:
        raise FileNotFoundError("No transcript files found on disk to upload to Google Drive.")
    folder = find_or_create_folder(api, root_folder_id, subfolder_name)
    uploaded: list[str] = []
    details: dict[str, dict[str, str]] = {}
    for path in existing_paths:
        if stopping is not None and stopping.is_set():
            raise DriveUploadCancelled("Google Drive upload cancelled during shutdown.")
        mime = MIME_TYPES.get(path.suffix.lower(), "application/octet-stream")
        media = MediaFileUpload(str(path), mimetype=mime, resumable=False)
        existing_id = _find_existing_file(api, folder["id"], path.name)
        if existing_id:
            item = api.files().update(
                fileId=existing_id,
                media_body=media,
                fields="id, name, webViewLink",
                supportsAllDrives=True,
            ).execute(num_retries=1)
        else:
            item = api.files().create(
                body={"name": path.name, "parents": [folder["id"]]},
                media_body=media,
                fields="id, name, webViewLink",
                supportsAllDrives=True,
            ).execute(num_retries=1)
        file_id = item.get("id") or existing_id
        details[file_key(path)] = {
            "id": file_id,
            "name": item.get("name") or path.name,
            "url": item.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view",
        }
        uploaded.append(path.name)
    return {
        "folder_id": folder["id"],
        "folder_name": folder["name"],
        "folder_url": folder["url"],
        "uploaded": uploaded,
        "files": details,
    }


def safe_drive_error(exc: Exception) -> str:
    if isinstance(exc, FileNotFoundError):
        return "Transcript files were not found on disk for Google Drive upload."
    if isinstance(exc, HttpError):
        reason = ""
        try:
            errors = json.loads(exc.content.decode("utf-8", errors="ignore")).get("error", {}).get("errors", [])
            reason = errors[0].get("reason", "") if errors else ""
        except Exception:
            pass
        if exc.resp.status == 401 or reason in {"authError", "insufficientPermissions"}:
            return "Google Drive permission missing or expired. Reconnect your Google account in Settings."
        if exc.resp.status == 404 or reason == "notFound":
            return "Selected Google Drive folder was not found. Choose a folder in Settings."
        if exc.resp.status == 403 and reason in {"accessNotConfigured", "forbidden"}:
            return "Google Drive API access was refused. Enable Google Drive API in your Google Cloud project and reconnect."
        return f"Google Drive request failed (HTTP {exc.resp.status})."
    return f"Google Drive operation failed ({type(exc).__name__}). Check connectivity and folder settings."


class DriveService(threading.Thread):
    """Serial Drive worker that runs independently of the YouTube upload thread."""

    def __init__(self, account_provider, emit):
        super().__init__(name="drive")
        self.account_provider, self.emit = account_provider, emit
        self.commands: queue.Queue[DriveUploadJob] = queue.Queue()
        self.stopping = threading.Event()

    def submit(self, job: DriveUploadJob) -> None:
        self.commands.put(job)

    def run(self) -> None:
        from .youtube import has_drive_scope
        while not self.stopping.is_set():
            try:
                job = self.commands.get(timeout=0.2)
            except queue.Empty:
                continue
            base = {"recording_id": job.recording_id, "version": job.version}
            api = None
            try:
                account = self.account_provider()
                if not account or not has_drive_scope(account):
                    self.emit("drive_failed", {**base, "error": "Reconnect your Google account in Settings → YouTube to grant Google Drive access."})
                    continue
                paths = [Path(p) for p in job.files]
                if not paths or not all(p.is_file() for p in paths):
                    raise FileNotFoundError("Transcript files were not found.")
                api = drive_api(Credentials.from_authorized_user_info(account["credentials"]))
                result = upload_transcript_files(api, job.root_folder_id, job.subfolder_name, paths,
                                                 stopping=self.stopping)
                self.emit("drive_done", {**base, **result})
            except Exception as exc:
                if self.stopping.is_set():
                    # Idempotent upload resumes after restart.
                    self.emit("drive_cancelled", base)
                else:
                    self.emit("drive_failed", {**base, "error": safe_drive_error(exc)})
            finally:
                if api:
                    try:
                        api.close()
                    except Exception:
                        pass
