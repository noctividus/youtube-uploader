# vMix YouTube Uploader

A Windows system-tray application for reviewing completed vMix recordings, transcribing them locally on the host GPU, uploading approved videos to YouTube, uploading transcript files to Google Drive, and sending authenticated webhook notifications.

## Features

- **vMix Recording Monitoring (default trigger):** Polls the read-only vMix HTTP XML API to track primary recording starts and stops, creating durable queue entries and opening the confirmation window when recording stops. Never remotely starts or stops vMix.
- **Explicit Approval & Safe Defaults:** Nothing uploads automatically. Every video requires explicit confirmation of channel, title, description, privacy (defaults to **Private**), and optional playlist before transfer. Source recordings are never modified or deleted.
- **Manual Queue & Recovery:** Add finished recordings anytime via **Add Video**, and recover interrupted vMix recordings (after disconnect, sleep, or restart) via **Mark Finished**, which runs the standard file-access and fingerprint checks.
- **Bundled Local GPU Transcription:** Automatically schedules local transcription after a configurable post-recording delay (default **5 minutes**) using bundled `faster-whisper` (`large-v3-turbo`, CUDA `float16` with automatic CPU `int8` fallback, Silero VAD, and bundled `ffmpeg.exe`). Displays a live progress bar in both the Queue and Review windows and writes `<stem>.txt`, `<stem>.srt`, and `<stem>.words.json` beside the recording.
- **Google Drive Transcript Upload:** Uploads completed `.txt`, `.srt`, and `.words.json` sidecars into a date-stamped subfolder (`<Selected Folder>/<YYYYMMDD> Transcripts/`) once the approved YouTube upload finishes. YouTube upload success is always persisted before Drive runs.
- **Authenticated Webhooks:** Durable SQLite outbox delivering JSON lifecycle events with Windows DPAPI-encrypted custom headers and bounded retries.
- **Copper Cue Dark UI:** Studio-grade PySide6 dark hardware interface (obsidian/graphite surfaces, burnished copper-amber accents, thin cue progress bars, semantic queue status colors, and Windows immersive dark title bars).

---

## Installation & First-Run Setup

Pre-built Windows x64 releases include Python, PySide6, `faster-whisper`, NVIDIA cuBLAS/cuDNN/NVRTC runtime DLLs, `onnxruntime` / Silero VAD, and `ffmpeg.exe` / `ffprobe.exe`.

1. **Setup EXE (recommended):** Run `vMixYouTubeUploader-<version>-windows-x64-setup.exe` for a per-user install (no admin rights required) with optional desktop and startup shortcuts.
2. **Portable ZIP:** Extract the entire `vMixYouTubeUploader-<version>-windows-x64-portable.zip` archive and launch `vMixYouTubeUploader.exe`.

> **Upgrading:** Close any running instance from the system tray (**Exit**) before installing or launching a new build. Both installed and portable builds share the same per-user data directory, and settings/history/credentials are retained across upgrades and uninstall.

### Runtime Data & Security

- **App data folder:** `%LOCALAPPDATA%\vMix YouTube Uploader\vMix YouTube Uploader\` (stores `settings.json`, `recordings.db`, `webhooks.db`, and rotating logs under `logs\uploader.log`).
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

## Transcription & Google Drive Workflow

1. **Trigger & Delay:** When a recording finishes and passes file readiness checks, the worker schedules transcription for `now + transcription_delay_minutes` (default **5 minutes**, configurable from `0` to `1440` minutes in **Settings → Transcription & Drive**).
2. **Engine & Hardware:** Runs `faster-whisper` (`large-v3-turbo` by default) with `vad_filter=True` (`min_silence_duration_ms=500`), `word_timestamps=True`, `beam_size=5`, and `condition_on_previous_text=False`. Decodes 16 kHz mono float32 PCM via bundled `ffmpeg.exe`. Uses CUDA `float16` on NVIDIA GPUs and falls back automatically to CPU `int8` if CUDA initialization fails.
3. **First-Run Model Download:** On first transcription, `faster-whisper` downloads the `large-v3-turbo` model (~1.6 GB) to the standard HuggingFace cache (`%USERPROFILE%\.cache\huggingface\hub`). Existing local caches are reused automatically.
4. **Live Progress:** Iterates the streaming segment generator and updates progress bars in both the Queue window (card banner + `TRANSCRIPT` column) and Review window in real time.
5. **Sidecar Files:** Written beside the source recording without modifying the video:
   - `<stem>.txt` — plain text, one segment per line (or `[No speech detected]` / `[No audio track]`)
   - `<stem>.srt` — standard SubRip captions
   - `<stem>.words.json` — metadata + word-level timestamps and probabilities
6. **Google Drive Upload:** When an approved video finishes uploading to YouTube **and** its transcript is ready (in either order), the app creates or reuses `<Selected Folder>/<YYYYMMDD> Transcripts/` in Google Drive and uploads/updates all three sidecar files idempotently. Double-click the `TRANSCRIPT` cell in the Queue window to open the Drive folder in your browser.

---

## Settings Reference

Open **Settings** from the system tray menu or the Queue window header:

| Tab | What you can configure |
| --- | --- |
| **Files** | Watched recording folders and allowed file extensions (used only when vMix trigger is disabled). |
| **Triggers** | **vMix** (default): enable/disable vMix mode, API URL (default `http://127.0.0.1:8088/api/`), poll interval, and live **Test connection**. **Stability Trigger** (filesystem mode only): stability period (default 60s) and periodic scan interval. |
| **Webhooks** | Add/remove HTTP endpoints, encrypted custom auth headers (e.g. `Authorization: Bearer ...`, `X-API-Key`), and subscribed lifecycle events (`recording_detected`, `recording_completed`, `upload_started`, `upload_completed`, `upload_failed`, `error`). |
| **General** | Tray notifications toggle, default video description template, and **Updates** (automatic update checks, current version, last checked time, **Check for updates now**). |
| **YouTube** | Import Desktop OAuth client JSON, **Connect / Refresh channel**, view connected channel, or **Disconnect**. |
| **Transcription & Drive** | Enable/disable automatic transcription, post-recording delay (minutes), Whisper model (`large-v3-turbo`, `large-v3`, `medium`, `small`, `base`, or custom), optional language code (blank = auto-detect), and **Browse Google Drive…** folder picker with live `<Folder>/<YYYYMMDD> Transcripts` preview. |

---

## Updates

The app can check [GitHub Releases](https://github.com/noctividus/youtube-uploader/releases) for a newer version and update itself after you agree.

- **When it checks:** about 15 seconds after startup, then every 24 hours, if **Settings → General → Updates → Automatically check for updates** is on (the default). Use **Check for updates now** there, or **Check for Updates…** in the tray menu, at any time. Checks run in the background and never block the queue.
- **When a newer stable release exists:** a dialog shows the new version, the release notes, and the download size, with **Update now**, **Later**, and **Skip this version**. **Skip this version** hides that version (and older ones) from automatic checks; a manual check still shows it. Drafts and prereleases are ignored.
- **Update now** downloads the Setup installer into the app data folder (`updates\<version>\`), showing progress. **Cancel download** stops it, and **Retry** resumes the partial download. The app then downloads `SHA256SUMS.txt` and checks the installer's SHA-256. If the checksum does not match, the file is deleted and nothing is installed.
- **Busy work:** if a YouTube upload, queued approved upload, transcription, or Google Drive upload is running, the app does not close it. It asks whether to **Install when finished** or **Postpone update**. Nothing about the update changes queue or approval state.
- **Install:** the app starts a small helper, shuts down cleanly, and the helper runs the verified installer silently (`/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /RELAUNCH=1`). Setup replaces the program files, keeps your settings, history, and credentials, and relaunches the app. The installer log is `updates\<version>\install.log`.
- **Portable copies** (extracted from the portable ZIP) and runs from source do not run the installer. The dialog instead offers **Open release page** and **Download portable ZIP** (also checksum-verified, saved in the updates folder). Close the app and replace the program files with the new ZIP contents.
- Nothing is downloaded or installed unless you click **Update now** (or **Download portable ZIP**).

Diagnostic check (prints JSON; the frozen app can write it to a file because it has no console):

```powershell
.\dist\vMixYouTubeUploader\vMixYouTubeUploader.exe --check-update C:\temp\update-check.json
```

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

The build script verifies pinned dependencies in `requirements-build.lock`, runs `pip check` and the full `pytest` suite, exports icons, builds the PyInstaller bundle (including NVIDIA cuBLAS/cuDNN/NVRTC DLLs, Silero VAD `.onnx`, `ffmpeg.exe`, and YouTube + Drive API discovery docs), runs the frozen `--self-test`, compiles the Inno Setup installer, creates the portable ZIP, and writes `SHA256SUMS.txt` and `RELEASE-NOTES.md` into ignored `releases\<version>\`.

- **Expected artifact sizes** (with bundled CUDA + FFmpeg): ~1.15 GB Setup EXE, ~1.60 GB Portable ZIP.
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
- **Portable copy offers the release page instead of Update now:** Only copies installed with Setup can update themselves. Download the new portable ZIP and replace the app files while the app is closed.
