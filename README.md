# vMix YouTube Uploader

A Windows system-tray application for reviewing completed vMix recordings, transcribing them locally on the host GPU, uploading approved videos to YouTube, uploading transcript files to Google Drive, and sending authenticated webhook notifications.

This README is the single guide to installing, using, and updating the app. Developers can find internal details in [docs/architecture.md](docs/architecture.md) and [AGENTS.md](AGENTS.md).

## Features

- **vMix Recording Monitoring (default trigger):** Polls the read-only vMix HTTP XML API to track primary recording starts and stops, creating durable queue entries and opening the confirmation window when recording stops. Never remotely starts or stops vMix.
- **Explicit Approval & Safe Defaults:** Nothing uploads automatically. Every video requires explicit confirmation of channel, title, description, privacy (defaults to **Private**), and optional playlist before transfer. Source recordings are never modified or deleted.
- **Manual Queue & Recovery:** Add finished recordings anytime via **Add Video**, and recover interrupted vMix recordings (after disconnect, sleep, or restart) via **Mark Finished**, which runs the standard file-access and fingerprint checks.
- **Bundled Local GPU Transcription:** Automatically schedules local transcription after a configurable post-recording delay (default **5 minutes**) using bundled `faster-whisper` (`large-v3-turbo`, CUDA `float16` with automatic CPU `int8` fallback, Silero VAD, and bundled `ffmpeg.exe`). Displays a live progress bar in both the Queue and Review windows and writes `<stem>.txt`, `<stem>.srt`, and `<stem>.words.json` beside the recording.
- **Google Drive Transcript Upload:** Uploads completed `.txt`, `.srt`, and `.words.json` sidecars into a date-stamped subfolder (`<Selected Folder>/<YYYYMMDD> Transcripts/`) as soon as you approve the recording, at the same time as the YouTube upload.
- **Authenticated Webhooks:** Durable SQLite outbox delivering JSON lifecycle events with Windows DPAPI-encrypted custom headers and bounded retries.
- **In-App Updates:** Checks GitHub Releases for new versions and installs an update only after you agree.
- **Copper Cue Dark UI:** Studio-grade PySide6 dark hardware interface (obsidian/graphite surfaces, burnished copper-amber accents, thin cue progress bars, semantic queue status colors, and Windows immersive dark title bars).

---

## Installation & First-Run Setup

Pre-built Windows x64 releases include Python, PySide6, `faster-whisper`, NVIDIA cuBLAS/cuDNN/NVRTC runtime DLLs, `onnxruntime` / Silero VAD, and `ffmpeg.exe` / `ffprobe.exe`.

1. From [GitHub Releases](https://github.com/noctividus/youtube-uploader/releases), download `vMixYouTubeUploader-<version>-windows-x64-setup.exe`. Each release contains the installer and `SHA256SUMS.txt`.
2. Optional: verify the download before running it. Download `SHA256SUMS.txt` into the same folder and compare the two values in PowerShell, replacing `<version>` with the release version:

   ```powershell
   Get-FileHash .\vMixYouTubeUploader-<version>-windows-x64-setup.exe -Algorithm SHA256
   Get-Content .\SHA256SUMS.txt
   ```

3. Run the installer. It installs for your Windows user only, with no administrator rights, by default in `%LOCALAPPDATA%\Programs\vMix YouTube Uploader`. You can optionally create a desktop shortcut and start the app when you sign in to Windows. The installer is unsigned, so Windows SmartScreen may show an unknown-publisher warning.
4. Launch **vMix YouTube Uploader** from the Start menu. The app runs in the system tray.
5. Connect your Google account as described in [Google Cloud & OAuth Setup](#google-cloud--oauth-setup).
6. In **Settings → Triggers**, leave **Use vMix recording events instead of folder monitoring** enabled (the default), enable the Web Controller in vMix, and click **Test connection**. To monitor folders instead, turn that option off and add folders in **Settings → Files**. Optionally configure **Transcription & Drive** and **Webhooks**, then click **Save**.

**One-time manual install for earlier versions:** v0.1.0, v0.2.0, and v0.3.0 do not have the in-app updater. If you use one of those versions, download the latest installer (the updater has been included since v0.4.0) and run it **once, by hand**. First wait for active uploads, transcriptions, and Drive uploads to finish, then choose **Exit** from the app's system tray menu. The installer upgrades the existing app and keeps your settings, history, and credentials. After that, later releases install automatically from inside the app when you approve them (see [Updates](#updates)).

To upgrade manually at any other time, follow the same steps: finish active work, exit the app, and run the newer installer. You can uninstall the app from Windows Settings; your per-user data is retained.

### Runtime Data & Security

- **App data folder:** `%LOCALAPPDATA%\vMix YouTube Uploader\vMix YouTube Uploader\` (stores `settings.json`, `queue.sqlite3`, `webhooks.sqlite3`, downloaded updates under `updates\`, and rotating logs under `logs\uploader.log`).
- **OAuth credentials & refresh tokens:** Stored in **Windows Credential Manager** via `keyring` (no plaintext fallback; never stored next to the EXE).
- **Webhook authentication headers:** Encrypted per Windows user via **Windows DPAPI**.

---

## Google Cloud & OAuth Setup

The app uses your own Google Cloud Desktop OAuth client for both YouTube uploads and Google Drive transcript uploads:

1. In [Google Cloud Console](https://console.cloud.google.com/), create or select a project.
2. Enable **both** APIs:
   - **YouTube Data API v3**
   - **Google Drive API**
3. Configure the OAuth consent screen and add your Google account as a Test User if the app is in Testing mode (unverified Google API projects may restrict uploads to **Private**).
4. Under **Credentials → Create Credentials → OAuth client ID**, choose **Desktop app** and download the client JSON file.
5. In vMix YouTube Uploader, open **Settings → YouTube**:
   - Click **Import OAuth client JSON…** and select the downloaded file.
   - Click **Connect / Refresh channel** and complete sign-in in your browser.

### OAuth Scopes & Upgrading from v0.1 / v0.2

The app requests:
- `https://www.googleapis.com/auth/youtube.force-ssl` (channel lookup, video upload, optional playlist placement)
- `https://www.googleapis.com/auth/drive` (browsing Drive folders and uploading dated transcript subfolders)

If you are upgrading from an earlier version that only authorized YouTube, open **Settings → YouTube → Connect / Refresh channel** once to grant Google Drive permission.

---

## Daily Use

The app lives in the Windows system tray. Closing a window does not exit the app; use **Exit** in the tray menu when you want to quit.

1. Finish a recording in vMix, or click **Add Video** in **Open Upload Queue** to add an existing file.
2. The review window opens for the completed recording. If it is closed, open **Open Upload Queue** from the tray menu, select the recording, and click **Upload**.
3. Check the YouTube channel, title, description, privacy (default **Private**), and optional playlist. Confirm to approve the upload, choose **Later** to review it later, or **Skip** to skip it. Nothing uploads without your approval.
4. Follow upload and transcription progress in the Queue window. Transcription and Google Drive uploads are described in [Transcription & Google Drive Workflow](#transcription--google-drive-workflow).
5. Use the tray menu to open **Settings**, pause or resume monitoring, check for updates, view logs, or exit.

---

## Transcription & Google Drive Workflow

1. **Trigger & Delay:** When a recording finishes and passes file readiness checks, the worker schedules transcription for `now + transcription_delay_minutes` (default **5 minutes**, configurable from `0` to `1440` minutes in **Settings → Transcription & Drive**).
2. **Engine & Hardware:** Runs `faster-whisper` (`large-v3-turbo` by default) with `vad_filter=True` (`min_silence_duration_ms=500`), `word_timestamps=True`, `beam_size=5`, and `condition_on_previous_text=False`. Decodes 16 kHz mono float32 PCM via bundled `ffmpeg.exe`. Uses CUDA `float16` on NVIDIA GPUs and falls back automatically to CPU `int8` if CUDA initialization fails.
3. **First-Run Model Download:** On first transcription, `faster-whisper` downloads the `large-v3-turbo` model (~1.6 GB) to the standard HuggingFace cache (`%USERPROFILE%\.cache\huggingface\hub`). Existing local caches are reused automatically.
4. **Live Progress:** Iterates the streaming segment generator and updates progress bars in both the Queue window (card banner + `TRANSCRIPT` column) and Review window in real time.
5. **Sidecar Files:** Written beside the source recording without modifying the video:
   - `<stem>.txt` — plain text, one segment per line (or `[No speech detected]` / `[No audio track]`)
   - `<stem>.srt` — standard SubRip captions
   - `<stem>.words.json` — metadata + word-level timestamps and probabilities
6. **Google Drive Upload:** As soon as you approve a recording **and** its transcript is ready, the app uploads the transcripts to Drive at the same time as the YouTube upload. If transcription finishes after you approve, the Drive upload starts right away, even while the video is still uploading. Recordings that are waiting for review or skipped are never sent to Drive. If a YouTube upload fails before the Drive upload has started, the Drive upload waits until you approve the recording again. The app creates or reuses `<Selected Folder>/<YYYYMMDD> Transcripts/` in Google Drive and uploads/updates all three sidecar files idempotently. Double-click the `TRANSCRIPT` cell in the Queue window to open the Drive folder in your browser.

---

## Settings Reference

Open **Settings** from the system tray menu or the Queue window header:

| Tab | What you can configure |
| --- | --- |
| **Files** | Watched recording folders and allowed file extensions (used only when vMix trigger is disabled). |
| **Triggers** | **vMix** (default): enable/disable vMix mode, API URL (default `http://127.0.0.1:8088/api/`), poll interval, and live **Test connection**. **Stability Trigger** (filesystem mode only): stability period (default 60s) and periodic scan interval. |
| **Webhooks** | Add/remove HTTP endpoints, encrypted custom auth headers (e.g. `Authorization: Bearer ...`, `X-API-Key`), and the events each endpoint receives. See [Webhooks](#webhooks) for the event list and payload. |
| **General** | Tray notifications toggle, default video description template, and **Updates** (automatic update checks, current version, last checked time, **Check for updates now**). |
| **YouTube** | Import Desktop OAuth client JSON, **Connect / Refresh channel**, view connected channel, or **Disconnect**. |
| **Transcription & Drive** | Enable/disable automatic transcription, post-recording delay (minutes), Whisper model (`large-v3-turbo`, `large-v3`, `medium`, `small`, `base`, or custom), optional language code (blank = auto-detect), and **Browse Google Drive…** folder picker with live `<Folder>/<YYYYMMDD> Transcripts` preview. |

---

## Webhooks

In **Settings → Webhooks**, add an endpoint URL, optional authentication headers such as `X-API-Key`, and choose which events to send. Each endpoint receives an HTTP POST with a JSON body and these headers: `Content-Type: application/json`, `X-Webhook-Id`, `X-Webhook-Event`, and any authentication headers you added.

Endpoints saved before v0.5.0 keep their existing choices. Select **Transcription Completed** and **Transcripts Uploaded** on those endpoints to receive the new events.

### Events

| Setting | `event` | Sent when | Extra `data` fields |
| --- | --- | --- | --- |
| **Recording Started** | `recording_started` | vMix starts recording, or folder monitoring sees a new file | `observed` (vMix) or `evidence` (folder monitoring) |
| **Recording Finished** | `recording_finished` | vMix stops recording, or a new file in a watched folder is stable | `evidence` (folder monitoring only) |
| **Transcription Completed** | `transcription_completed` | The local `.txt`, `.srt`, and `.words.json` files have been written | `transcription` |
| **Upload Started** | `upload_started` | You approve a recording and the YouTube upload starts | `attempt_id`, `channel_id`, `privacy` |
| **Upload Finished** | `upload_finished` | The video has been created on YouTube | `attempt_id`, `youtube_id`, `youtube_url`, and `drive` (`null` if the transcripts are not in Drive yet) |
| **Transcripts Uploaded** | `transcripts_uploaded` | All transcript files have been uploaded to Google Drive | `drive`, `transcription` |
| **Error** | `error` | An upload, transcription, Drive upload, monitoring, or other operation fails | `operation`, `message`; YouTube upload errors also include `attempt_id` and `ambiguous` |

Because Drive and YouTube uploads run at the same time, `transcripts_uploaded` can arrive before or after `upload_finished`. `transcription_completed` usually arrives before you approve the recording.

### Payload

Every request uses this version 2 envelope:

```json
{
  "id": "3b1f9c2e-5d0a-4f6e-9a7b-1c2d3e4f5a6b",
  "event": "transcripts_uploaded",
  "version": 2,
  "occurred_at": "2026-12-25T04:10:00.000000+00:00",
  "data": {
    "recording": {
      "id": 42,
      "filename": "talk.mp4",
      "size": 2147483648,
      "title": "Talk",
      "source": "vmix",
      "recorded_at": "2026-12-25T03:30:00.000000+00:00",
      "recording_date": "2026-12-24",
      "status": "Uploading",
      "youtube_id": null,
      "youtube_url": null
    },
    "transcription": {
      "status": "completed",
      "language": "en",
      "model": "large-v3-turbo",
      "duration_seconds": 3600.5,
      "word_count": 8120,
      "has_speech": true
    },
    "drive": {
      "folder_id": "FOLDER_ID",
      "folder_name": "20261224 Transcripts",
      "folder_url": "https://drive.google.com/drive/folders/FOLDER_ID",
      "files": {
        "txt": {"id": "TXT_ID", "name": "talk.txt", "url": "https://drive.google.com/file/d/TXT_ID/view"},
        "srt": {"id": "SRT_ID", "name": "talk.srt", "url": "https://drive.google.com/file/d/SRT_ID/view"},
        "words": {"id": "WORDS_ID", "name": "talk.words.json", "url": "https://drive.google.com/file/d/WORDS_ID/view"}
      }
    }
  }
}
```

- `data.recording` is included on every event about a recording. General errors such as a lost vMix connection omit it.
- `recorded_at` is the file's modification time in UTC. `recording_date` is the local date used for the `YYYYMMDD Transcripts` folder. Both are `null` on a `recording_started` event sent before the recording file exists.
- `status` is the recording's queue status when the event fired. `youtube_id` and `youtube_url` are `null` until the YouTube upload finishes.
- `transcription.language` and `transcription.duration_seconds` can be `null`.
- `drive` is `null` on `upload_finished` when the transcripts are not in Drive yet, or when they were uploaded by a version before v0.5.0 that did not save Drive file IDs.
- Payloads never include transcript text, credentials, tokens, or upload session URLs.
- Failed deliveries are retried, up to three attempts in total, with the same `id`, so receivers can ignore repeats.

---

## Updates

The app checks [GitHub Releases](https://github.com/noctividus/youtube-uploader/releases) for newer stable versions and updates itself only after you click **Update now**. If you are still on v0.3.0 or earlier, first do the one-time manual install described in [Installation & First-Run Setup](#installation--first-run-setup).

### Checking for updates

- **Automatic checks:** The app checks about 15 seconds after startup and then every 24 hours while it is running. Checks run in the background. If you are reviewing a recording when an automatic check finds an update, the update dialog waits until the review window closes.
- **Turning automatic checks on or off:** In **Settings → General → Updates**, select or clear **Automatically check for updates** and click **Save**. It is on by default. The same section shows the current version and when the app last checked.
- **Manual checks:** Choose **Check for Updates…** from the system tray menu, or click **Check for updates now** in **Settings → General → Updates**. Manual checks work even when automatic checks are off, and they also show a version you previously chose to skip.

### The update dialog

When a newer version is available, the dialog shows the new and current versions, the download size, and the release notes.

| Button | What it does |
| --- | --- |
| **Update now** | Downloads and verifies the installer, then installs it and restarts the app. |
| **Later** | Closes the dialog without downloading anything. The update is offered again at a later automatic check or a manual check. |
| **Skip this version** | Closes the dialog and stops automatic checks from offering this version. A newer version will still be offered automatically. |

### Download, verification, and restart

1. The dialog shows download progress. **Cancel download** stops the download; **Retry** resumes it.
2. The app compares the downloaded installer with the SHA-256 checksum in that release's `SHA256SUMS.txt`. Only a matching file is installed. If the checksum does not match, the downloaded file is deleted and nothing is installed. If the checksum file is missing, the update also stops.
3. The app closes, installs the update silently, and **starts again automatically**. Your settings, queue history, and Google credentials are preserved. Windows itself does not need to restart.

### If an upload or transcription is running

The update never interrupts a YouTube upload (including an approved upload that has not finished), a transcription, or a Google Drive upload. After the download is verified, the app tells you what is still running:

- **Install when finished:** the app installs the update and restarts automatically once that work is done.
- **Postpone update:** keeps the current version running. Choose **Check for Updates…** later to install the update that was already downloaded.

Your queue and approvals are not changed by the update.

If you run the app from source, it can still check for updates, but **Update now** is disabled. Update the source checkout instead.

---

## Local Development & Testing

Requires **Windows x64** and **Python 3.12+**.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.lock
.\.venv\Scripts\python.exe -m pip install -e . --no-deps
```

### Running the App from Source

```powershell
.\.venv\Scripts\python.exe -m vmix_youtube_uploader
```

Use `--data-dir <path>` to run with an isolated temporary state directory.

To test the update check without opening the app (writes JSON to the given file, or prints it from source):

```powershell
.\.venv\Scripts\python.exe -m vmix_youtube_uploader --check-update
.\dist\vMixYouTubeUploader\vMixYouTubeUploader.exe --check-update C:\temp\update-check.json
```

### Running the Offline Test Suite

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

All tests run completely offline without a live vMix instance, YouTube account, Google Drive account, or GPU download. `pyproject.toml` configures `cache_dir` and `--basetemp` under ignored `build/` to avoid Windows `%TEMP%` permission issues.

---

## Building Windows Releases Locally

Releases are built locally on Windows (no CI builds). Requires [Inno Setup 6/7](https://jrsoftware.org/isinfo.php) and `ffmpeg.exe` / `ffprobe.exe` (default `C:\ffmpeg\bin`, or set `FFMPEG_BIN_DIR`).

```powershell
.\scripts\build.ps1
```

The build script verifies pinned dependencies in `requirements-build.lock`, runs `pip check` and the full `pytest` suite, exports icons, builds the PyInstaller bundle (including NVIDIA cuBLAS/cuDNN/NVRTC DLLs, Silero VAD `.onnx`, `ffmpeg.exe`, and YouTube + Drive API discovery docs), runs the frozen `--self-test`, compiles the Inno Setup installer, and puts the installer, `SHA256SUMS.txt`, and `RELEASE-NOTES.md` into ignored `releases\<version>\`.

- **Release files:** Upload only the Setup EXE (~1.15 GB with bundled CUDA + FFmpeg) and `SHA256SUMS.txt` as release assets; `RELEASE-NOTES.md` is the text of the release.

- `scripts\build.ps1` **never** tags, pushes, or publishes. Publishing to GitHub Releases is only triggered explicitly via `scripts\publish_release.py` or the VS Code **Uploader: Build and publish GitHub release** task.

---

## Troubleshooting

- **Interrupted vMix recording stuck in queue:** If vMix disconnects, pauses, or the app restarts mid-recording, the row is marked *Recording interrupted / stop unconfirmed*. Once vMix has stopped recording, select the row and click **Mark Finished** (in the Queue or Review window) to run file-access and fingerprint checks and move it to *Ready for Review*.
- **"Reconnect your Google account to grant Google Drive permission":** Enable **Google Drive API** in your Google Cloud project, then click **Settings → YouTube → Connect / Refresh channel**.
- **Transcription running slowly (CPU fallback):** Check `logs\uploader.log` for CUDA initialization details. An NVIDIA GPU with a current CUDA 12-compatible driver is required for `float16` GPU acceleration; otherwise the engine automatically falls back to CPU `int8`.
- **Ambiguous upload failure ("I checked YouTube Studio…"):** If a network drop or restart occurs mid-upload and the resumable session cannot be verified, the app blocks automatic retries to prevent duplicate videos. Check YouTube Studio first, then check the confirmation box in the Review window if you want to retry.
- **Logs & state location:** Click **View Logs** in the tray menu, or open `%LOCALAPPDATA%\vMix YouTube Uploader\vMix YouTube Uploader\logs\uploader.log`.
- **Update check fails or says rate limited:** Update checks use the unauthenticated public GitHub API, which limits requests per IP address. Wait and try **Check for updates now** later, or download the release from the [releases page](https://github.com/noctividus/youtube-uploader/releases). Network or certificate errors are logged in `logs\uploader.log`.
- **SHA-256 verification failed:** The downloaded installer did not match `SHA256SUMS.txt` and was deleted. Try again; if it repeats, download the installer manually from the releases page.
- **Update downloaded but not installed:** If you chose **Postpone update** while work was running, use **Check for Updates…** later to install the already downloaded and verified installer.
- **Update fails to install or the app does not reopen:** Check `updates\<version>\install.log` in the app data folder, or install the latest release manually as described in [Installation & First-Run Setup](#installation--first-run-setup).
