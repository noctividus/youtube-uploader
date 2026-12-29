# Architecture and decisions

## Ownership and storage

`models.py`, `database.py`, `files.py`, `monitor.py`, `vmix.py`, `transcription.py`, and `drive.py` contain domain logic without Qt dependencies. A single `Worker` QThread owns the SQLite connection, vMix HTTP polling, filesystem checks, configuration writes, transcription scheduling, and watchdog lifecycle. UI commands enter a thread-safe queue; immutable recording snapshots return through Qt signals. Watchdog callbacks only mark discovery dirty. vMix requests use bounded connect/read timeouts and run off the GUI thread.

The database uses WAL, FULL synchronous writes, transactions, schema constraints, and `PRAGMA user_version` migrations:
- **Version 1:** Core recording identity, review metadata, approval, and upload lifecycle fields.
- **Version 2:** Recording `source` (`filesystem`, `vmix`, `manual`) and `vmix_state`.
- **Version 3:** `upload_attempts` history table, `current_attempt`, and `upload_ambiguous` duplicate-risk tracking.
- **Version 4:** Transcription and Google Drive columns (`transcription_status`, `transcription_due_at`, `transcription_progress`, `transcription_error`, `transcript_txt`, `transcript_srt`, `transcript_json`, `drive_status`, `drive_folder_url`, `drive_error`).
- **Version 5:** `drive_folder_id`, `drive_folder_name`, `drive_files` (JSON map of `txt`, `srt`, and `words` to their Drive `id`, `name`, and `url`), and `transcription_meta` (JSON summary of the transcription without transcript text). Existing rows are kept; rows uploaded before version 5 have no stored Drive IDs.

Unknown newer schema versions fail visibly rather than rewriting data. Application settings use an fsynced temporary JSON file followed by atomic replacement. Neither source videos nor user credentials are stored in the repository.

Exit stops accepting interaction, signals the worker, cancels/joins background transcription, YouTube, Drive, and webhook threads cleanly, and keeps the UI event loop responsive while watchdog shuts down and SQLite closes. There is no forced worker termination.

## Identity and file readiness

vMix is the default trigger, superseding filesystem discovery and stability timers. The filesystem rules below apply only when vMix is explicitly disabled. In vMix mode, the API's primary recording filename supplies the path, a recording-start observation creates a durable provisional queue row, and a confirmed stop schedules upload confirmation. Rows acquire the real file identity once the path can be statted, preserving the provisional row ID where possible and merging with any previously known file identity to avoid duplicate queue entries.

**Unchanged file preservation:** When vMix re-observes an existing file identity whose `size` and `mtime_ns` are unchanged, `database.py` and `vmix.py` preserve its existing `status`, `hidden`, `deferred`, `upload_ambiguous`, and YouTube/transcription metadata rather than resetting it to Waiting. Only a genuine content-version change resets state and clears prior approval.

vMix mode retains filename changes as primary recording segments and schedules each observed segment on stop. It does not infer filenames from directory contents. Stop confirmation opens a window even if the file is not yet readable; metadata actions wait for nonempty contents, exclusive access, and a consistent sampled fingerprint. A late filesystem update refreshes the open window without losing edited metadata. Startup idle states and connection failures never generate synthetic recording-stop events. Active rows become `interrupted` after disconnect/restart, and are reattached only when vMix explicitly names the active file again—or explicitly recovered by the user via **Mark Finished**, which runs the normal existence, exclusive-access, and fingerprint checks before marking the row `Ready for Review`. Previously confirmed stops can finish their access checks after restart without reopening windows automatically.

The Windows key combines volume/device ID, file ID, and file birth timestamp. Size and nanosecond modification timestamp identify the observed content version. A normalized absolute path is a fallback only when the filesystem provides no file ID; rename recognition is then limited. Two independently copied files are separate recordings even if their contents match. No full-video hash is computed.

Readiness requires a continuously observed, nonempty, unchanged size/timestamp for the configured stability interval (filesystem mode) or confirmed vMix stop, then a `CreateFileW` read handle with sharing disabled. A busy file restarts the interval. A bounded SHA-256 sample of the beginning, middle, and end (at most 192 KiB) is saved at completion; the file is statted again after sampling.

## Queue transitions and recovery

Readiness and automatic review eligibility are separate. The first successful scan of each watched directory/extension combination establishes its baseline: existing files become ready without a popup. New arrivals and subsequent content changes in already watched scopes become eligible for automatic review after completion.

| Trigger | Result |
| --- | --- |
| New file, including existing file found at startup | Waiting for File Completion; no approval |
| Stable, accessible file passes verification | Ready for Review (and schedules transcription if enabled) |
| Later | Ready for Review with persisted deferral and edited metadata |
| Skip | Skipped; no further automatic review for unchanged content |
| Remove from queue | Skipped and hidden; retain suppression record and source file |
| Re-observed unchanged vMix file | Preserves existing status, hidden, deferred, and upload_ambiguous flags |
| Observed content changes | Waiting; clears old approval, suppression, completion, upload, transcription, and Drive fields |
| Ready file disappears or becomes busy | Waiting; revokes readiness |
| Interrupted vMix recording + Mark Finished | Runs file-access & fingerprint checks; transitions to Ready for Review if valid |
| Restart | Ready/Detecting return to Waiting; in-flight `transcribing` resets to `pending`; `drive_status='uploading'` resets to `pending` |
| Interrupted Approved/Uploading state | Failed, with approval cleared and duplicate-risk acknowledgment required |
| Unchanged Uploaded/Skipped state | Remains Uploaded/Skipped |

The queue tracks the latest observed version of each file identity. Every approved upload creates a separate row in `upload_attempts` with frozen source identity, path, fingerprint, metadata, channel ID, and playlist ID. Progress and outcomes update that attempt; file replacement never deletes earlier results. Only the current attempt may update its queue row.

The worker resets readiness observation after a long scheduling gap (over `max(10, vmix_poll_seconds * 2)` seconds) and on resume from Pause. The controller checks Windows desktop availability before presenting pending reviews, keeps one review window open at a time, and never calls activation methods for automatic reviews.

## Local GPU transcription pipeline

`transcription.py` implements an offline-testable `TranscriptionEngine` and a dedicated serial `TranscriptionService` background thread owned by `Worker`:

- **Scheduling:** When a recording reaches `Ready for Review` with `transcription_enabled=True`, the worker persists `transcription_status='pending'` and `transcription_due_at = now + transcription_delay_minutes` (default 5 minutes). On each worker tick, `due_transcriptions()` dispatches due jobs one at a time.
- **CUDA DLL registration:** Before importing `faster_whisper` / `ctranslate2` on Windows, `setup_cuda_dlls()` locates bundled or venv-installed `nvidia/*/bin` directories (cuBLAS, cuDNN, NVRTC), registers them with `os.add_dll_directory()`, and prepends them to `PATH`.
- **FFmpeg PCM decode:** `probe_media()` and `decode_audio_ffmpeg()` locate bundled `ffmpeg.exe` / `ffprobe.exe` (under `_internal/ffmpeg/` when frozen, or `C:\ffmpeg\bin` / `PATH` in dev) and decode audio to a 16 kHz mono `float32` NumPy array (`-vn -ac 1 -ar 16000 -f f32le pipe:1`), bypassing `av` container-decode incompatibilities.
- **Model & streaming progress:** Loads `WhisperModel(model_name, device="cuda", compute_type="float16")` with automatic fallback to `device="cpu", compute_type="int8"`. Runs `vad_filter=True` (`min_silence_duration_ms=500`), `word_timestamps=True`, `beam_size=5`, `condition_on_previous_text=False`. Iterates the lazy segment generator and emits throttled progress events (`0.05 + 0.95 * min(1.0, segment.end / info.duration)`) to drive live Qt progress bars.
- **Sidecars & invalidation:** Writes `<stem>.txt`, `<stem>.srt`, and `<stem>.words.json` atomically alongside the source video without modifying the source file. Every event carries the recording's `(identity, size, mtime_ns)` version; stale results for a modified file are discarded. Shutdown cancels active transcription cleanly between segments.

## Google Drive transcript upload

`drive.py` handles Google Drive folder browsing and dated transcript uploads using the same Desktop OAuth credential stored in Windows Credential Manager (requiring the `drive` scope alongside `youtube.force-ssl`):

- **Concurrent dispatch:** `DriveService` is a dedicated thread with its own Google credentials object and HTTP client, so transcript uploads run alongside the YouTube upload. A Drive upload becomes eligible when `transcription_status == 'completed'`, `drive_status == 'none'`, a `drive_folder_id` is configured, and the recording is either explicitly approved (`approved=1` with `Approved / Queued` or `Uploading`) or already `Uploaded`. The worker dispatches immediately on approval and on every tick, so a transcription that finishes after approval uploads right away.
- **Approval gate:** `Ready for Review`, `Skipped`, hidden, and `Failed` recordings never start a Drive upload. A Drive upload already in progress finishes even if YouTube fails meanwhile. A Drive failure only changes Drive columns.
- **Stale results:** Drive events carry the file version and apply only to the expected state transition. While a Drive upload is running, a requested re-transcription waits. A Drive upload interrupted by shutdown returns to `none` and is retried idempotently after restart when the recording is still eligible.
- **Idempotency:** `find_or_create_folder()` locates or creates `<YYYYMMDD> Transcripts` inside the user's selected root folder (using the local date of the recording file's modification time). `upload_transcript_files()` updates existing files with matching names in that subfolder or creates new ones, preventing duplicate sidecars on retry.

## YouTube connection and transfer

`youtube_service.py` runs OAuth, YouTube uploads, and Google Drive folder browsing on a dedicated serial Python thread, separate from vMix polling and GPU transcription. It returns events through the worker's command queue; only the Qt worker writes SQLite. Account changes are blocked during a YouTube or Drive transfer. Desktop OAuth uses a random loopback port, state verification, and PKCE with a three-minute sign-in timeout. The explicit Windows keyring backend stores the imported client and refresh credentials, without a plaintext fallback. Google API errors are sanitized before reaching UI/logs.

`youtube.py` checks the currently authorized channel against the approved channel ID before insertion. Uploads use 8 MiB resumable chunks, bounded retries within one known session, and progress/speed/ETA events. The custom authorized transport excludes only `308` from `httplib2` redirect codes and uses a 120-second socket timeout. Retry delays honor `Retry-After` (both integer seconds and HTTP-date values) capped at **10 minutes** (`MAX_RETRY_AFTER_SECONDS = 600.0`) and remain interruptible on shutdown.

The video ID and URL are persisted as soon as creation succeeds, before optional playlist placement. Playlist or Drive failure is surfaced as a warning without losing the YouTube result.

## UI visual theme (Copper Cue)

`theme.py` implements the **Copper Cue** dark studio-hardware PySide6 theme applied globally in `main.py` via `apply_theme(app)`:

- **Style & Palette:** `CopperCueStyle(QProxyStyle)` wraps Qt's `Fusion` style to paint antialiased vector checkmarks and combo-box chevrons without external image assets, paired with an obsidian/graphite `QPalette` (`#0E1013` canvas, `#16191E` base, `#20242B` surface, `#2B303A` raised) and burnished copper-amber accents (`#E07A38` primary, `#F3985B` hover, `#C4632A` pressed).
- **QSS & Semantic Roles:** Dynamic Qt properties (`variant="primary" | "danger"`, `role="title" | "section" | "muted" | "mono" | "error" | "warning" | "success" | "live"`) style buttons, underline `QTabBar` tabs, recessed inputs, slim 8px scrollbars, and 6px gradient cue progress bars. `status_color()` and `transcript_color()` apply semantic foreground colors to Queue table cells.
- **Windows Dark Title Bar:** An app-level event filter calls `apply_dark_titlebar()` (`dwmapi.DwmSetWindowAttribute` with `DWMWA_USE_IMMERSIVE_DARK_MODE = 20`, fallback `19`) on top-level window `Show` events, safely guarded as a no-op on non-Windows or headless/offscreen runs.

## GitHub Releases updater

`updater.py` checks `https://api.github.com/repos/noctividus/youtube-uploader/releases/latest` without authentication (descriptive User-Agent, timeouts, ETag/`If-None-Match`, and graceful handling of 403/429 rate limits and network errors). Drafts, prereleases, and unparsable tags are ignored. Versions are compared numerically (`v0.4.0` → `0.4.0`, prereleases sort before the final release). The running version comes from package metadata, falling back to the frozen EXE version resource; the build bundles the app's own distribution metadata.

`UpdateManager` (GUI thread coordination only) starts a check about 15 seconds after startup and every 24 hours when `Settings.auto_check_updates` is enabled, plus manual checks from Settings and the tray menu. HTTP runs on daemon threads and reports back through Qt signals. Check state (ETag, last checked time, skipped version) is stored in `updates.json` in the per-user data directory, separate from `settings.json`, so saving Settings cannot clobber it. The last release payload is cached in `updates-latest.json` so a 304 response can still be evaluated. Automatic prompts wait while a review window is open, to avoid overlapping approval windows.

On **Update now**, the Setup asset is downloaded to `updates/<version>/` with `.part` files and HTTP Range resume, progress reporting, and cancellation. `SHA256SUMS.txt` is fetched and the SHA-256 must match before install; a mismatch deletes the download. Before launching Setup, `active_jobs()` checks the worker's YouTube/Drive and transcription busy flags and queue records that are uploading, approved/queued, transcribing, or uploading to Drive. If any are active, the user chooses to install when they finish (polled every 3 seconds) or postpone. The updater never writes queue, approval, or upload state.

Installation writes `apply-update.cmd`, which waits for the app process to exit (up to 3 minutes) and then runs the installer with `/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /SP- /RELAUNCH=1`. The app then shuts down through its normal clean shutdown. `installer.iss` relaunches the app after a silent install only when `/RELAUNCH=1` is passed, and `CloseApplications=yes` lets Restart Manager close a lingering instance. Every packaged (frozen) copy uses this installer path. When the app runs unfrozen from source, installation is disabled and the dialog shows a message.

`--check-update [FILE]` performs one check, prints JSON (and writes it to FILE), and exits. It is used to verify GitHub API access and TLS in the frozen build.

## Webhook delivery

The monitoring worker snapshots selected endpoints into a separate durable SQLite outbox when an event occurs. A dedicated HTTP thread delivers JSON without blocking monitoring, transcription, or uploads. Headers use current-user Windows DPAPI encryption, retries preserve the event ID (at-least-once delivery, 3-attempt limit), and HTTP redirects, ambient netrc, and environment proxies are disabled.

Payload version 2 (`webhooks.PAYLOAD_VERSION`) keeps the envelope `id`, `event`, `version`, `occurred_at`, and `data`. `recording_payload()` builds `data.recording`, `transcription_payload()` reads the stored `transcription_meta` (falling back to the `.words.json` sidecar for older rows), and `drive_payload()` builds `data.drive` from the version 5 columns or returns `null`. `transcription_completed` and `transcripts_uploaded` fire only when the database accepts that state transition, so repeated or stale worker results are ignored. The event list and fields are documented in the [README](../README.md#webhooks).

## Manual queue entries

The queue file picker submits `add_video` to the worker. `ManualQueue` validates extension, nonempty size, access, and a stable snapshot during fingerprinting before marking the record as manual and ready. Active or interrupted vMix recordings cannot be bypassed.

## Local Windows releases

`scripts/build.ps1` drives `scripts/build_release.py`: dependency/version checks against `requirements-build.lock`, `pip check`, offline `pytest`, icon exports, a PyInstaller folder bundle (`packaging/uploader.spec`), a frozen `--self-test`, then Inno Setup. Each release publishes only the setup EXE and a `SHA256SUMS.txt` containing its checksum.

`packaging/uploader.spec` explicitly collects:
- Application icon (`app.ico`) and Windows keyring backend.
- Google API discovery documents (`youtube.v3.json` and `drive.v3.json`).
- `faster_whisper` Silero VAD `.onnx` assets, `onnxruntime`, `ctranslate2`, and package metadata.
- Pip-installed NVIDIA CUDA runtime DLLs preserving `nvidia/<pkg>/bin/` layout.
- `ffmpeg.exe`, `ffprobe.exe`, and their shared DLLs under `ffmpeg/`.

Versioned artifacts, `SHA256SUMS.txt`, and `RELEASE-NOTES.md` live in ignored `releases/<version>/`. Frozen production processes expose `vMixYouTubeUploader.Running` as a Windows mutex so Setup/Uninstall require closing the app cleanly rather than terminating active uploads or transcriptions.
