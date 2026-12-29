# vMix YouTube Uploader — contributor instructions

## Scope and source of truth

Build and maintain a reliable Windows system-tray application for reviewing completed vMix recordings, transcribing them locally on the host GPU, uploading approved videos to YouTube, uploading transcripts to Google Drive, and delivering authenticated webhooks. See `README.md`, the single guide for end users, for user setup and usage and `docs/architecture.md` for current state, schema, transcription, Drive, and recovery rules. (`docs/project-brief.md` and `docs/implementation-plan.md` remain as historical v0.1 MVP references.)

The user has authorized the local review workflow, vMix integration, YouTube connection/uploads, bundled local GPU transcription (`faster-whisper`), Google Drive dated transcript uploads, authenticated webhook delivery, Copper Cue PySide6 dark UI styling, local Windows packaging, and an in-app GitHub Releases updater that installs only after the user clicks Update now. vMix mode supersedes folder watching and stability timers by default. The local release task uses PyInstaller and Inno Setup; GitHub hosts locally built release assets uploaded manually or by the explicit publish task and must not run builds.

## Stack and architecture

- Python 3.12+, PySide6 (with `theme.py` Copper Cue dark theme), watchdog, requests, SQLite (WAL, schema migrations), Google YouTube Data API v3 + Google Drive API v3 and OAuth libraries, `faster-whisper` / `ctranslate2` / `onnxruntime` / `numpy` + bundled CUDA DLLs and FFmpeg, Windows Credential Manager (`keyring`) + DPAPI, pytest, and PyInstaller.
- Keep domain models, persistence, completion detection, transcription, Drive upload, and upload state transitions independent of GUI code and independently testable.
- Keep network calls, directory scans, GPU transcription, and uploads off the Qt GUI thread. Use Qt signals/slots for UI updates.
- Use type hints, clear module boundaries, and rotating structured logs. Avoid unnecessary frameworks and services.
- Store runtime settings, database, and logs in the user's Windows application data directory, never alongside the executable.

## Required safety and reliability behavior

- Never upload without explicit approval. Default privacy is Private.
- Never delete or modify source recordings as part of uploading, transcribing, or removing queue entries.
- In filesystem mode, require configurable stability (default 60 seconds) and Windows access checks. In vMix mode, a confirmed recording-stop event replaces the stability timer; keep access checks and revalidate the file immediately before upload.
- Identify files using more than filenames. Reconcile persisted state on startup without resurfacing unchanged uploaded or skipped recordings, and preserve unchanged queue state when vMix re-observes the same file version.
- Queue newly discovered existing recordings for review; never auto-upload them.
- Persist metadata, approval, progress, transcription/Drive state, and upload outcomes transactionally. An altered file must not inherit approval or stale transcripts for an earlier version.
- Google Drive transcript uploads may start only after explicit approval and run concurrently with the YouTube upload. A Drive error must never lose, delay, or roll back a YouTube upload.
- Process uploads sequentially by default. Do not automatically retry ambiguous outcomes that could produce duplicate videos. Require confirmation when safe session recovery is unavailable.
- Do not hardcode, log, commit, or package OAuth credentials, tokens, or resumable session secrets. Use secure credential storage.
- vMix integration is optional, read-only, and resilient to disconnection. Do not remotely start or stop recording.
- Avoid focus stealing and overlapping approval windows. Preserve pending work across lock, sleep, restart, and shutdown.

## Working practices

- Inspect existing files and Git status before edits; preserve unrelated user work.
- Implement features as usable slices, not mock production integrations or pseudocode. Mocks belong in tests only.
- Add meaningful tests for state transitions, file completion, file identity, persistence, recovery, transcription, Drive upload, UI theming, and API error handling as capabilities are implemented.
- Tests must run completely offline without a live vMix instance, YouTube/Drive account, or model download. Use temporary files/databases and controlled clocks where appropriate.
- Run the checks relevant to the change. Report what passed, what was not run, and what needs manual Windows/vMix/Google verification.
- Keep setup and packaging instructions accurate; do not document commands as working until the relevant files exist and checks have been performed.
- Do not publish, push, or create external resources unless requested.

## Current implementation checkpoint

Dependencies and package configuration live in `pyproject.toml`. Run `.\.venv\Scripts\python.exe -m pytest -q` for the offline suite. Live Google authorization, real video uploads, and live Drive uploads require interactive validation by the user; automated tests must never upload to a real channel or Drive account.

Use `scripts/build.ps1` or the VS Code **Uploader: Build Windows release** task for release artifacts in ignored `releases/<version>/`. Maintain `requirements-build.lock` when intentionally upgrading dependencies. The frozen self-check needs a normal Windows desktop/logon session to validate Credential Manager; a sandbox can deny this access. Never bundle local state or credentials. The explicit **Uploader: Build and publish GitHub release** task may push committed source, create a version tag, and publish assets when the user runs it. The build-only task must never publish or tag; do not invoke publication during automated validation.

## Updates

The in-app updater (`updater.py`) must never download or install without an explicit **Update now** click, must verify the installer against the release `SHA256SUMS.txt`, and must not shut the app down while an upload, transcription, or Drive upload is active. It must not modify queue or approval state. In-app installation is disabled when running from source. See `docs/architecture.md`.
