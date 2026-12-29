"""GitHub Releases update checks, verified downloads, and the Copper Cue update dialogs.

Network work (release checks and downloads) never runs on the Qt GUI thread.
Nothing here installs an update unless the user explicitly clicks "Update now",
and the installer is only launched after active upload/transcription/Drive jobs
have finished and the application has shut down cleanly.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import requests

from .theme import set_button_variant, set_widget_role

log = logging.getLogger(__name__)

GITHUB_REPO = "noctividus/youtube-uploader"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE_URL = f"https://github.com/{GITHUB_REPO}/releases"
APP_MUTEX_NAME = "vMixYouTubeUploader.Running"
INSTALLER_APP_ID = "{39B1F19A-BDBC-45C8-BA04-0BA69C0F9C70}_is1"
CHECKSUM_ASSET = "SHA256SUMS.txt"
CHECK_INTERVAL_SECONDS = 24 * 60 * 60
STARTUP_DELAY_MS = 15_000
REQUEST_TIMEOUT = (10, 30)
DOWNLOAD_TIMEOUT = (10, 60)
CHUNK_SIZE = 256 * 1024
STATE_FILE = "updates.json"
# Diagnostic override for end-to-end testing only; never set in normal use.
FAKE_VERSION_ENV = "VMIX_UPLOADER_FAKE_VERSION"

SETUP_ASSET_RE = re.compile(r"^vMixYouTubeUploader-(?P<version>[0-9][^-]*)-windows-x64-setup\.exe$", re.I)
PORTABLE_ASSET_RE = re.compile(r"^vMixYouTubeUploader-(?P<version>[0-9][^-]*)-windows-x64-portable\.zip$", re.I)


class UpdateError(Exception):
    """A user-presentable update failure."""


class UpdateCancelled(Exception):
    """The user cancelled a download."""


# ---------------------------------------------------------------- versions

_VERSION_RE = re.compile(
    r"^v?(?P<release>\d+(?:\.\d+)*)(?:[-_.]?(?P<pre>a|b|rc|alpha|beta|pre|dev)\.?(?P<pre_n>\d+)?)?"
    r"(?:\+.*)?$",
    re.I,
)
_PRE_ORDER = {"dev": 0, "a": 1, "alpha": 1, "b": 2, "beta": 2, "pre": 3, "rc": 3}


def parse_version(value: str) -> tuple[tuple[int, ...], tuple[int, int]] | None:
    """Parse 'v0.4.0' / '0.4' / '1.0.0-rc1' into a comparable key, or None if invalid."""
    if not isinstance(value, str):
        return None
    match = _VERSION_RE.match(value.strip())
    if not match:
        return None
    release = tuple(int(part) for part in match.group("release").split("."))
    release = release + (0,) * max(0, 3 - len(release))
    while len(release) > 3 and release[-1] == 0:
        release = release[:-1]
    pre = match.group("pre")
    if pre:
        pre_key = (_PRE_ORDER[pre.lower()], int(match.group("pre_n") or 0))
    else:
        pre_key = (4, 0)
    return release, pre_key


def compare_versions(left: str, right: str) -> int:
    """Return -1, 0, or 1 comparing two version strings. Invalid versions sort lowest."""
    a, b = parse_version(left), parse_version(right)
    if a is None or b is None:
        return (a is not None) - (b is not None)
    return (a > b) - (a < b)


def is_newer(candidate: str, current: str) -> bool:
    if parse_version(candidate) is None or parse_version(current) is None:
        return False
    return compare_versions(candidate, current) > 0


def normalize_version(tag: str) -> str:
    tag = (tag or "").strip()
    return tag[1:] if tag[:1] in {"v", "V"} else tag


def _windows_file_version(path: str) -> str | None:
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        version = ctypes.WinDLL("version")
        size = version.GetFileVersionInfoSizeW(path, None)
        if not size:
            return None
        buffer = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(path, 0, size, buffer):
            return None
        pointer = ctypes.c_void_p()
        length = wintypes.UINT()
        if not version.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)):
            return None

        class FixedFileInfo(ctypes.Structure):
            _fields_ = [("signature", wintypes.DWORD), ("struct_version", wintypes.DWORD),
                        ("file_version_ms", wintypes.DWORD), ("file_version_ls", wintypes.DWORD)]

        info = ctypes.cast(pointer, ctypes.POINTER(FixedFileInfo)).contents
        return (f"{info.file_version_ms >> 16}.{info.file_version_ms & 0xFFFF}."
                f"{info.file_version_ls >> 16}")
    except Exception:
        return None


def installed_version() -> str:
    """Version of the running app: package metadata, then the frozen EXE version resource."""
    fake = os.environ.get(FAKE_VERSION_ENV, "").strip()
    if fake and parse_version(fake) is not None:
        return normalize_version(fake)
    try:
        from importlib.metadata import version
        return version("vmix-youtube-uploader")
    except Exception:
        pass
    if getattr(sys, "frozen", False):
        found = _windows_file_version(sys.executable)
        if found:
            return found
    return "0.0.0"


# ---------------------------------------------------------------- install mode

def _registry_install_location() -> str | None:
    if os.name != "nt":
        return None
    try:
        import winreg
    except ImportError:
        return None
    subkey = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{INSTALLER_APP_ID}"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for access in (winreg.KEY_READ | winreg.KEY_WOW64_64KEY, winreg.KEY_READ | winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(root, subkey, 0, access) as key:
                    value, _ = winreg.QueryValueEx(key, "InstallLocation")
                    if value:
                        return str(value)
            except OSError:
                continue
    return None


def _same_dir(left: Path, right: Path) -> bool:
    try:
        return os.path.normcase(str(left.resolve())) == os.path.normcase(str(right.resolve()))
    except OSError:
        return os.path.normcase(str(left)) == os.path.normcase(str(right))


def is_installed_copy(executable: str | None = None, frozen: bool | None = None,
                      install_location: str | None = None, lookup: bool = True) -> bool:
    """True when running the copy installed by the Inno Setup installer.

    Portable ZIP copies, and runs from source, are not installed copies. The
    installer registers its AppId uninstall key with InstallLocation; the app
    directory must match it and contain the uninstaller.
    """
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if not frozen:
        return False
    exe_dir = Path(executable or sys.executable).parent
    location = install_location if (install_location is not None or not lookup) else _registry_install_location()
    if location and _same_dir(exe_dir, Path(location.strip().strip('"'))) and (exe_dir / "unins000.exe").is_file():
        return True
    if location:
        return False
    # Fallback when the uninstall entry is missing: default per-user location plus uninstaller.
    default = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "vMix YouTube Uploader"
    return bool(os.environ.get("LOCALAPPDATA")) and _same_dir(exe_dir, default) and (exe_dir / "unins000.exe").is_file()


# ---------------------------------------------------------------- releases

@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    url: str
    size: int


@dataclass(frozen=True)
class ReleaseInfo:
    version: str
    tag: str
    name: str
    notes: str
    page_url: str
    published_at: str
    setup: ReleaseAsset | None = None
    portable: ReleaseAsset | None = None
    checksums: ReleaseAsset | None = None


@dataclass
class CheckResult:
    status: str  # update_available | up_to_date | skipped | no_release | not_modified | rate_limited | error
    current_version: str
    release: ReleaseInfo | None = None
    message: str = ""
    etag: str = ""
    checked_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @property
    def ok(self) -> bool:
        return self.status in {"update_available", "up_to_date", "skipped", "no_release", "not_modified"}


def user_agent(current: str) -> str:
    return f"vMixYouTubeUploader/{current} (+https://github.com/{GITHUB_REPO})"


def parse_release(payload: dict) -> ReleaseInfo | None:
    """Build a ReleaseInfo from a GitHub release object; None for drafts/prereleases/invalid tags."""
    if not isinstance(payload, dict) or payload.get("draft") or payload.get("prerelease"):
        return None
    tag = str(payload.get("tag_name") or "")
    version = normalize_version(tag)
    if parse_version(version) is None:
        return None
    setup = portable = checksums = None
    for asset in payload.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if not url.startswith("https://"):
            continue
        item = ReleaseAsset(name, url, int(asset.get("size") or 0))
        if SETUP_ASSET_RE.match(name):
            setup = item
        elif PORTABLE_ASSET_RE.match(name):
            portable = item
        elif name.lower() == CHECKSUM_ASSET.lower():
            checksums = item
    return ReleaseInfo(
        version=version, tag=tag, name=str(payload.get("name") or tag),
        notes=str(payload.get("body") or ""), page_url=str(payload.get("html_url") or RELEASES_PAGE_URL),
        published_at=str(payload.get("published_at") or ""), setup=setup, portable=portable, checksums=checksums,
    )


def check_latest_release(current: str, etag: str = "", skipped_version: str = "", manual: bool = False,
                         session: requests.Session | None = None, url: str = LATEST_RELEASE_URL) -> CheckResult:
    """Query GitHub's latest release (unauthenticated). Never raises."""
    http = session or requests
    headers = {"Accept": "application/vnd.github+json", "User-Agent": user_agent(current),
               "X-GitHub-Api-Version": "2022-11-28"}
    if etag:
        headers["If-None-Match"] = etag
    try:
        response = http.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as exc:
        return CheckResult("error", current, message=f"Could not reach GitHub: {type(exc).__name__}.")
    new_etag = response.headers.get("ETag", "") or etag
    if response.status_code == 304:
        return CheckResult("not_modified", current, etag=new_etag, message="No change since the last check.")
    if response.status_code in {403, 429}:
        remaining = response.headers.get("X-RateLimit-Remaining")
        if response.status_code == 429 or remaining == "0" or "rate limit" in response.text[:500].lower():
            return CheckResult("rate_limited", current, etag=etag,
                               message="GitHub API rate limit reached. Try again later.")
        return CheckResult("error", current, etag=etag, message="GitHub refused the update check (HTTP 403).")
    if response.status_code == 404:
        return CheckResult("no_release", current, etag=new_etag, message="No published release was found.")
    if response.status_code != 200:
        return CheckResult("error", current, etag=etag,
                           message=f"GitHub returned HTTP {response.status_code}.")
    try:
        payload = response.json()
    except ValueError:
        return CheckResult("error", current, etag=etag, message="GitHub returned an unreadable response.")
    release = parse_release(payload)
    if release is None:
        return CheckResult("no_release", current, etag=new_etag, message="No stable release was found.")
    if not is_newer(release.version, current):
        return CheckResult("up_to_date", current, release, f"Version {current} is up to date.", new_etag)
    if not manual and skipped_version and compare_versions(release.version, skipped_version) <= 0:
        return CheckResult("skipped", current, release,
                           f"Version {release.version} was skipped.", new_etag)
    return CheckResult("update_available", current, release,
                       f"Version {release.version} is available.", new_etag)


# ---------------------------------------------------------------- state

@dataclass
class UpdateState:
    etag: str = ""
    last_checked: str = ""
    skipped_version: str = ""
    latest_version: str = ""

    @classmethod
    def load(cls, path: Path) -> "UpdateState":
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return cls()
            return cls(**{k: str(raw.get(k) or "") for k in ("etag", "last_checked", "skipped_version", "latest_version")})
        except (OSError, ValueError):
            return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.__dict__, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)


# ---------------------------------------------------------------- checksums and downloads

def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse '<sha256>  <filename>' lines (also tolerates the binary-mode '*' prefix)."""
    result: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            continue
        name = parts[1].strip()
        if name.startswith("*"):
            name = name[1:]
        result[Path(name.replace("\\", "/")).name] = parts[0].lower()
    return result


def sha256_file(path: Path, cancelled: threading.Event | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            if cancelled is not None and cancelled.is_set():
                raise UpdateCancelled()
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def fetch_expected_checksum(release: ReleaseInfo, session: requests.Session | None = None,
                            asset_name: str = "") -> str:
    if release.checksums is None:
        raise UpdateError("This release has no SHA256SUMS.txt, so the download cannot be verified.")
    http = session or requests
    try:
        response = http.get(release.checksums.url, headers={"User-Agent": user_agent(release.version)},
                            timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise UpdateError(f"Could not download {CHECKSUM_ASSET}: {type(exc).__name__}.") from exc
    sums = parse_sha256sums(response.text)
    expected = sums.get(asset_name)
    if not expected:
        raise UpdateError(f"{CHECKSUM_ASSET} does not list {asset_name}.")
    return expected


def download_asset(asset: ReleaseAsset, destination: Path, progress: Callable[[int, int], None] | None = None,
                   cancelled: threading.Event | None = None, session: requests.Session | None = None,
                   current_version: str = "") -> Path:
    """Download to destination (resuming a partial .part file when the server supports ranges)."""
    http = session or requests
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    existing = partial.stat().st_size if partial.exists() else 0
    if asset.size and existing > asset.size:
        partial.unlink(missing_ok=True)
        existing = 0
    if asset.size and existing == asset.size:
        os.replace(partial, destination)
        return destination
    headers = {"User-Agent": user_agent(current_version or asset.name), "Accept": "application/octet-stream"}
    if existing:
        headers["Range"] = f"bytes={existing}-"
    try:
        with http.get(asset.url, headers=headers, stream=True, timeout=DOWNLOAD_TIMEOUT) as response:
            if existing and response.status_code == 206:
                mode, done = "ab", existing
            elif response.status_code == 200:
                mode, done = "wb", 0
            elif response.status_code == 416:
                partial.unlink(missing_ok=True)
                raise UpdateError("The partial download was rejected; please try again.")
            else:
                raise UpdateError(f"Download failed: HTTP {response.status_code}.")
            total = asset.size
            length = response.headers.get("Content-Length")
            if not total and length and length.isdigit():
                total = int(length) + done
            with partial.open(mode) as stream:
                if progress:
                    progress(done, total)
                for chunk in response.iter_content(CHUNK_SIZE):
                    if cancelled is not None and cancelled.is_set():
                        raise UpdateCancelled()
                    if not chunk:
                        continue
                    stream.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, total)
    except requests.RequestException as exc:
        raise UpdateError(f"Download interrupted: {type(exc).__name__}. Click Retry to resume.") from exc
    if cancelled is not None and cancelled.is_set():
        raise UpdateCancelled()
    size = partial.stat().st_size
    if total and size != total:
        raise UpdateError(f"Download incomplete ({size} of {total} bytes). Click Retry to resume.")
    os.replace(partial, destination)
    return destination


def verify_download(path: Path, expected: str, cancelled: threading.Event | None = None) -> None:
    actual = sha256_file(path, cancelled)
    if actual.lower() != expected.lower():
        path.unlink(missing_ok=True)
        raise UpdateError("SHA-256 verification failed. The downloaded file did not match the published "
                          "checksum and was deleted. The update was not installed.")


# ---------------------------------------------------------------- busy jobs

def active_jobs(worker, records) -> list[str]:
    """Describe upload / transcription / Drive work that an update must not interrupt."""
    jobs: list[str] = []
    if getattr(worker, "youtube_busy", False):
        jobs.append("a YouTube or Google Drive operation")
    if getattr(worker, "transcription_busy", False):
        jobs.append("a transcription")
    for record in records or []:
        status = getattr(record, "status", None)
        name = Path(getattr(record, "path", "") or "").name
        if str(getattr(status, "value", status)) == "Uploading":
            jobs.append(f"upload of {name}")
        elif str(getattr(status, "value", status)) == "Approved / Queued":
            jobs.append(f"queued upload of {name}")
        if getattr(record, "transcription_status", "") == "transcribing":
            jobs.append(f"transcription of {name}")
        if getattr(record, "drive_status", "") == "uploading":
            jobs.append(f"Drive upload of {name}")
    unique: list[str] = []
    for job in jobs:
        if job not in unique:
            unique.append(job)
    return unique


# ---------------------------------------------------------------- installer hand-off

def updates_dir(data_dir: Path) -> Path:
    return Path(data_dir) / "updates"


def write_install_helper(installer: Path, app_exe: Path, pid: int, directory: Path,
                         relaunch: bool = True) -> Path:
    """Write a detached cmd helper that waits for this process to exit, then runs the installer silently."""
    directory.mkdir(parents=True, exist_ok=True)
    helper = directory / "apply-update.cmd"
    log_path = directory / "install.log"
    params = "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /SP-"
    if relaunch:
        params += " /RELAUNCH=1"
    script = "\r\n".join([
        "@echo off",
        "setlocal",
        f'set "PID={int(pid)}"',
        "set /a TRIES=0",
        ":wait",
        'tasklist /FI "PID eq %PID%" /NH 2>nul | find "%PID%" >nul',
        "if errorlevel 1 goto install",
        "set /a TRIES+=1",
        "if %TRIES% GEQ 180 goto install",
        "ping -n 2 127.0.0.1 >nul",
        "goto wait",
        ":install",
        f'"{installer}" {params} /LOG="{log_path}"',
        "exit /b %ERRORLEVEL%",
        "",
    ])
    helper.write_bytes(script.replace("\r\n", "\n").replace("\n", "\r\n").encode("mbcs" if os.name == "nt" else "utf-8"))
    return helper


def launch_install_helper(helper: Path) -> None:
    flags = 0
    if os.name == "nt":
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                 | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    subprocess.Popen(["cmd.exe", "/c", str(helper)], cwd=str(helper.parent), close_fds=True,
                     creationflags=flags, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)


def format_size(size: int) -> str:
    if size <= 0:
        return "unknown size"
    if size >= 1024 ** 3:
        return f"{size / 1024 ** 3:.2f} GB"
    return f"{size / 1024 ** 2:.1f} MB"


def format_checked(value: str) -> str:
    if not value:
        return "Never"
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value


# ---------------------------------------------------------------- dialogs

from PySide6.QtCore import Qt, QUrl, Signal  # noqa: E402
from PySide6.QtGui import QDesktopServices  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton, QTextBrowser, QVBoxLayout,
)


class UpdateDialog(QDialog):
    """Copper Cue dialog offering an available update."""

    UPDATE, LATER, SKIP, OPEN_PAGE, DOWNLOAD_PORTABLE = "update", "later", "skip", "open_page", "download_portable"
    download_requested = Signal(str)

    def __init__(self, release: ReleaseInfo, current_version: str, installed: bool, parent=None):
        super().__init__(parent)
        self.release = release
        self.installed = installed
        self.choice = self.LATER
        self.setWindowTitle("Update available - vMix YouTube Uploader")
        self.setModal(False)
        self.resize(620, 520)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        eyebrow = QLabel("SOFTWARE UPDATE")
        set_widget_role(eyebrow, "eyebrow")
        layout.addWidget(eyebrow)
        heading = QLabel(f"Version {release.version} is available")
        set_widget_role(heading, "section")
        layout.addWidget(heading)
        asset = release.setup if installed else release.portable
        size = format_size(asset.size) if asset else "unknown size"
        kind = "installer" if installed else "portable ZIP"
        published = ""
        if release.published_at:
            try:
                published = " · published " + datetime.fromisoformat(
                    release.published_at.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d")
            except ValueError:
                published = ""
        self.summary = QLabel(f"New version: {release.version} · Installed version: {current_version} · Download: {kind}, {size}{published}")
        set_widget_role(self.summary, "muted")
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        notes_label = QLabel("RELEASE NOTES")
        set_widget_role(notes_label, "eyebrow")
        layout.addWidget(notes_label)
        self.notes = QTextBrowser()
        self.notes.setOpenExternalLinks(True)
        self.notes.setMarkdown(release.notes.strip() or "_No release notes were provided._")
        layout.addWidget(self.notes, 1)

        self.notice = QLabel()
        self.notice.setWordWrap(True)
        set_widget_role(self.notice, "muted")
        if installed:
            self.notice.setText("The download is verified with SHA-256 before anything is installed. "
                                "If an upload or transcription is running, the update waits until it finishes.")
        else:
            self.notice.setText("This is a portable copy (not installed with Setup), so it cannot update itself. "
                                "Open the release page or download the portable ZIP, then replace the app files "
                                "while the app is closed. Your settings and history are stored separately.")
        layout.addWidget(self.notice)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(6)
        self.progress.hide()
        layout.addWidget(self.progress)
        self.progress_label = QLabel()
        set_widget_role(self.progress_label, "muted")
        self.progress_label.hide()
        layout.addWidget(self.progress_label)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.skip_button = QPushButton("Skip this version")
        self.later_button = QPushButton("Later")
        buttons.addWidget(self.skip_button)
        buttons.addStretch()
        buttons.addWidget(self.later_button)
        self.cancel_button = QPushButton("Cancel download")
        self.cancel_button.hide()
        if installed:
            self.primary_button = QPushButton("Update now")
            buttons.addWidget(self.cancel_button)
            buttons.addWidget(self.primary_button)
            self.primary_button.clicked.connect(lambda: self._choose(self.UPDATE))
        else:
            self.secondary_button = QPushButton("Download portable ZIP")
            self.secondary_button.setEnabled(release.portable is not None)
            self.primary_button = QPushButton("Open release page")
            buttons.addWidget(self.cancel_button)
            buttons.addWidget(self.secondary_button)
            buttons.addWidget(self.primary_button)
            self.primary_button.clicked.connect(lambda: self._choose(self.OPEN_PAGE))
            self.secondary_button.clicked.connect(lambda: self._choose(self.DOWNLOAD_PORTABLE))
        set_button_variant(self.primary_button, "primary")
        self.primary_button.setDefault(True)
        layout.addLayout(buttons)
        self.skip_button.clicked.connect(lambda: self._choose(self.SKIP))
        self.later_button.clicked.connect(lambda: self._choose(self.LATER))

    def _choose(self, choice: str) -> None:
        self.choice = choice
        if choice in {self.UPDATE, self.DOWNLOAD_PORTABLE}:
            # Keep the dialog open to show download progress; the controller starts the download.
            self.download_requested.emit(choice)
            return
        if choice == self.OPEN_PAGE:
            self.accept()
        else:
            self.reject()


    def set_downloading(self, downloading: bool) -> None:
        self.progress.setVisible(downloading)
        self.progress_label.setVisible(downloading or bool(self.progress_label.text()))
        self.cancel_button.setVisible(downloading)
        self.primary_button.setEnabled(not downloading)
        self.skip_button.setEnabled(not downloading)
        self.later_button.setEnabled(not downloading)
        if hasattr(self, "secondary_button"):
            self.secondary_button.setEnabled(not downloading and self.release.portable is not None)

    def set_progress(self, done: int, total: int) -> None:
        if total > 0:
            self.progress.setRange(0, 1000)
            self.progress.setValue(int(1000 * min(done, total) / total))
            self.progress_label.setText(f"Downloading… {format_size(done)} of {format_size(total)} "
                                        f"({100 * min(done, total) / total:.1f}%)")
        else:
            self.progress.setRange(0, 0)
            self.progress_label.setText(f"Downloading… {format_size(done)}")

    def set_status(self, text: str, error: bool = False) -> None:
        self.progress_label.show()
        self.progress_label.setText(text)
        set_widget_role(self.progress_label, "error" if error else "muted")

    def offer_retry(self) -> None:
        self.set_downloading(False)
        if self.installed:
            self.primary_button.setText("Retry")
        elif hasattr(self, "secondary_button"):
            self.secondary_button.setText("Retry download")


class BusyJobsDialog(QDialog):
    """Ask whether to install after active jobs finish."""

    def __init__(self, jobs: list[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Update ready - vMix YouTube Uploader")
        self.resize(520, 240)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        heading = QLabel("Work is still in progress")
        set_widget_role(heading, "section")
        layout.addWidget(heading)
        detail = QLabel("The update was downloaded and verified, but installing it now would interrupt:\n\n• "
                        + "\n• ".join(jobs)
                        + "\n\nYou can install automatically once this work finishes, or postpone the update.")
        detail.setWordWrap(True)
        layout.addWidget(detail)
        row = QHBoxLayout()
        row.addStretch()
        self.postpone = QPushButton("Postpone update")
        self.wait = QPushButton("Install when finished")
        set_button_variant(self.wait, "primary")
        row.addWidget(self.postpone)
        row.addWidget(self.wait)
        layout.addLayout(row)
        self.postpone.clicked.connect(self.reject)
        self.wait.clicked.connect(self.accept)


def open_release_page(release: ReleaseInfo | None = None) -> None:
    QDesktopServices.openUrl(QUrl(release.page_url if release else RELEASES_PAGE_URL))


# ---------------------------------------------------------------- Qt coordinator

from PySide6.QtCore import QObject, QTimer  # noqa: E402


class _Bridge(QObject):
    check_done = Signal(object, bool)
    progress = Signal(object, int, int)
    download_done = Signal(object, str, str)  # token, path, error ("" ok, "cancelled")


class UpdateManager(QObject):
    """Coordinates update checks, prompts, downloads, and the installer hand-off on the GUI thread."""

    status_changed = Signal(str)
    install_requested = Signal()

    def __init__(self, data_dir: Path, *, auto_enabled: Callable[[], bool], jobs: Callable[[], list[str]],
                 busy_ui: Callable[[], bool] | None = None, installed: bool | None = None,
                 current_version: str | None = None, parent=None):
        super().__init__(parent)
        self.data_dir = Path(data_dir)
        self.state_path = self.data_dir / STATE_FILE
        self.state = UpdateState.load(self.state_path)
        self.auto_enabled = auto_enabled
        self.jobs = jobs
        self.busy_ui = busy_ui or (lambda: False)
        self.installed = is_installed_copy() if installed is None else installed
        self.current_version = current_version or installed_version()
        self.dialog: UpdateDialog | None = None
        self.checking = False
        self.downloading = False
        self.pending_prompt: tuple[ReleaseInfo, bool] | None = None
        self.ready_installer: tuple[ReleaseInfo, Path] | None = None
        self.waiting_for_jobs = False
        self.installing = False
        self.cancelled = threading.Event()
        self.last_result: CheckResult | None = None
        self._token = 0
        self.bridge = _Bridge(self)
        self.bridge.check_done.connect(self._check_done)
        self.bridge.progress.connect(self._progress)
        self.bridge.download_done.connect(self._download_done)
        self.daily_timer = QTimer(self)
        self.daily_timer.setInterval(CHECK_INTERVAL_SECONDS * 1000)
        self.daily_timer.timeout.connect(self._scheduled_check)
        self.prompt_timer = QTimer(self)
        self.prompt_timer.setInterval(2000)
        self.prompt_timer.timeout.connect(self._try_pending_prompt)
        self.jobs_timer = QTimer(self)
        self.jobs_timer.setInterval(3000)
        self.jobs_timer.timeout.connect(self._check_waiting_jobs)

    # ---- scheduling
    def start(self) -> None:
        QTimer.singleShot(STARTUP_DELAY_MS, self._scheduled_check)
        self.daily_timer.start()

    def stop(self) -> None:
        self.daily_timer.stop()
        self.prompt_timer.stop()
        self.jobs_timer.stop()
        self.cancelled.set()

    def _scheduled_check(self) -> None:
        if self.auto_enabled():
            self.check(manual=False)

    def check(self, manual: bool = False) -> None:
        if self.checking or self.downloading or self.installing:
            if manual:
                self.status_changed.emit("An update check or download is already in progress.")
            return
        if self.dialog is not None and self.dialog.isVisible():
            if manual:
                self.dialog.raise_()
                self.dialog.activateWindow()
            return
        if self.ready_installer is not None and manual:
            self._after_download_ready(*self.ready_installer)
            return
        self.checking = True
        if manual:
            self.status_changed.emit("Checking for updates…")
        state = self.state
        current = self.current_version

        def run() -> None:
            result = check_latest_release(current, etag=state.etag, skipped_version=state.skipped_version,
                                          manual=manual)
            if result.status == "not_modified":
                cached = self._cached_release()
                if cached is None:
                    result = check_latest_release(current, skipped_version=state.skipped_version, manual=manual)
                    cached = result.release
                if cached is not None and result.status == "not_modified":
                    result.release = cached
                    if is_newer(cached.version, current):
                        if not manual and state.skipped_version and compare_versions(
                                cached.version, state.skipped_version) <= 0:
                            result.status = "skipped"
                        else:
                            result.status = "update_available"
                    else:
                        result.status = "up_to_date"
                        result.message = f"Version {current} is up to date."
            try:
                self.bridge.check_done.emit(result, manual)
            except RuntimeError:
                pass

        threading.Thread(target=run, name="update-check", daemon=True).start()

    def _cached_release(self) -> ReleaseInfo | None:
        path = self.data_dir / "updates-latest.json"
        try:
            return parse_release(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return None

    def _cache_release(self, release: ReleaseInfo) -> None:
        payload = {
            "tag_name": release.tag, "name": release.name, "body": release.notes,
            "html_url": release.page_url, "published_at": release.published_at,
            "draft": False, "prerelease": False,
            "assets": [{"name": a.name, "browser_download_url": a.url, "size": a.size}
                       for a in (release.setup, release.portable, release.checksums) if a is not None],
        }
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            (self.data_dir / "updates-latest.json").write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass

    def _check_done(self, result: CheckResult, manual: bool) -> None:
        self.checking = False
        self.last_result = result
        if result.ok:
            self.state.last_checked = result.checked_at
            if result.etag:
                self.state.etag = result.etag
            if result.release is not None:
                self.state.latest_version = result.release.version
                self._cache_release(result.release)
            try:
                self.state.save(self.state_path)
            except OSError:
                log.warning("Could not save update state")
        log.info("Update check (%s): %s %s", "manual" if manual else "automatic", result.status, result.message)
        if result.status == "update_available" and result.release is not None:
            self.status_changed.emit(f"Version {result.release.version} is available.")
            self.pending_prompt = (result.release, manual)
            self._try_pending_prompt()
            return
        if manual:
            if result.status in {"up_to_date", "skipped"}:
                if result.status == "skipped" and result.release is not None:
                    self.status_changed.emit(f"Version {result.release.version} is available (previously skipped).")
                else:
                    self.status_changed.emit(f"You're up to date (version {self.current_version}). {self.describe_state()}")
                if result.status == "skipped" and result.release is not None:
                    self.pending_prompt = (result.release, True)
                    self._try_pending_prompt()
                    return
            else:
                self.status_changed.emit((result.message or "Update check failed.") + " " + self.describe_state())
        self.status_changed.emit(self.describe_state())

    def describe_state(self) -> str:
        text = f"Last checked: {format_checked(self.state.last_checked)}"
        if self.state.skipped_version:
            text += f" · Skipped version: {self.state.skipped_version}"
        return text

    def _try_pending_prompt(self) -> None:
        if self.pending_prompt is None:
            self.prompt_timer.stop()
            return
        release, manual = self.pending_prompt
        # Avoid overlapping approval windows and stealing focus from a review in progress.
        if not manual and self.busy_ui():
            self.prompt_timer.start()
            return
        self.prompt_timer.stop()
        self.pending_prompt = None
        self.show_dialog(release)

    def show_dialog(self, release: ReleaseInfo) -> None:
        if self.dialog is not None:
            self.dialog.close()
            self.dialog.deleteLater()
        dialog = UpdateDialog(release, self.current_version, self.installed)
        self.dialog = dialog
        dialog.download_requested.connect(lambda choice: self._start_download(release, choice))
        dialog.cancel_button.clicked.connect(self.cancel_download)
        dialog.finished.connect(lambda code: self._dialog_finished(dialog))
        dialog.show()
        dialog.raise_()

    def _dialog_finished(self, dialog: UpdateDialog) -> None:
        if dialog.choice == dialog.SKIP:
            self.state.skipped_version = dialog.release.version
            try:
                self.state.save(self.state_path)
            except OSError:
                pass
            self.status_changed.emit(self.describe_state())
        elif dialog.choice == dialog.OPEN_PAGE:
            open_release_page(dialog.release)
        if self.downloading and dialog is self.dialog:
            self.cancelled.set()
        if dialog is self.dialog:
            self.dialog = None

    # ---- download
    def _start_download(self, release: ReleaseInfo, choice: str) -> None:
        if self.downloading:
            return
        asset = release.setup if choice == UpdateDialog.UPDATE else release.portable
        if asset is None:
            if self.dialog:
                self.dialog.set_status("This release does not include the expected download. Opening the release page.", True)
            open_release_page(release)
            return
        if release.checksums is None:
            if self.dialog:
                self.dialog.set_status("This release has no SHA256SUMS.txt, so the download cannot be verified. "
                                       "Opening the release page instead.", True)
            open_release_page(release)
            return
        self.downloading = True
        self.cancelled = threading.Event()
        cancelled = self.cancelled
        self._token += 1
        token = self._token
        if self.dialog:
            self.dialog.set_downloading(True)
            self.dialog.set_status("Starting download…")
        directory = updates_dir(self.data_dir) / release.version
        destination = directory / asset.name
        portable = choice != UpdateDialog.UPDATE
        current = self.current_version

        def run() -> None:
            error = ""
            path = ""
            try:
                expected = fetch_expected_checksum(release, asset_name=asset.name)
                if destination.is_file() and sha256_file(destination, cancelled) == expected:
                    path = str(destination)
                else:
                    destination.unlink(missing_ok=True)
                    download_asset(asset, destination, cancelled=cancelled, current_version=current,
                                   progress=lambda done, total: self._emit_progress(token, done, total))
                    self._emit_progress(token, -1, -1)
                    verify_download(destination, expected, cancelled)
                    path = str(destination)
            except UpdateCancelled:
                error = "cancelled"
            except UpdateError as exc:
                error = str(exc)
            except Exception as exc:  # never crash the GUI thread's worker silently
                log.exception("Update download failed")
                error = f"Update download failed: {type(exc).__name__}."
            try:
                self.bridge.download_done.emit((token, release, portable), path, error)
            except RuntimeError:
                pass

        threading.Thread(target=run, name="update-download", daemon=True).start()

    def _emit_progress(self, token: int, done: int, total: int) -> None:
        try:
            self.bridge.progress.emit(token, done, total)
        except RuntimeError:
            pass

    def cancel_download(self) -> None:
        if self.downloading:
            self.cancelled.set()

    def _progress(self, token: int, done: int, total: int) -> None:
        if token != self._token or self.dialog is None:
            return
        if done < 0:
            self.dialog.set_status("Verifying SHA-256 checksum…")
            self.dialog.progress.setRange(0, 0)
            return
        self.dialog.set_progress(done, total)

    def _download_done(self, info: tuple, path: str, error: str) -> None:
        token, release, portable = info
        if token != self._token:
            return
        self.downloading = False
        dialog = self.dialog
        if error == "cancelled":
            if dialog:
                dialog.set_downloading(False)
                dialog.set_status("Download cancelled. Click Retry to resume.")
                dialog.offer_retry()
            return
        if error:
            log.warning("Update download error: %s", error)
            if dialog:
                dialog.set_downloading(False)
                dialog.set_status(error, True)
                dialog.offer_retry()
            return
        if portable:
            if dialog:
                dialog.set_downloading(False)
                dialog.set_status(f"Verified download saved to {path}")
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))
            return
        if dialog:
            dialog.set_status("Download verified.")
            dialog.close()
        self.ready_installer = (release, Path(path))
        self._after_download_ready(release, Path(path))

    # ---- install
    def _after_download_ready(self, release: ReleaseInfo, installer: Path) -> None:
        jobs = self.jobs()
        if jobs:
            prompt = BusyJobsDialog(jobs)
            if prompt.exec() == QDialog.DialogCode.Accepted:
                self.waiting_for_jobs = True
                self.jobs_timer.start()
                self.status_changed.emit(f"Update {release.version} will install when current work finishes.")
            else:
                self.status_changed.emit(f"Update {release.version} downloaded; install it later from Check for Updates.")
            return
        self._install(release, installer)

    def _check_waiting_jobs(self) -> None:
        if not self.waiting_for_jobs or self.ready_installer is None:
            self.jobs_timer.stop()
            return
        if self.jobs():
            return
        self.jobs_timer.stop()
        self.waiting_for_jobs = False
        self._install(*self.ready_installer)

    def _install(self, release: ReleaseInfo, installer: Path) -> None:
        if self.jobs():
            self.waiting_for_jobs = True
            self.jobs_timer.start()
            return
        if not installer.is_file():
            self.ready_installer = None
            self.status_changed.emit("The downloaded installer is missing. Check for updates again.")
            return
        try:
            helper = write_install_helper(installer, Path(sys.executable), os.getpid(), installer.parent)
            launch_install_helper(helper)
        except OSError as exc:
            self.status_changed.emit(f"Could not start the installer: {exc}")
            return
        self.installing = True
        log.info("Launching verified installer for version %s and shutting down", release.version)
        self.install_requested.emit()


# ---------------------------------------------------------------- CLI

def cli_check_update(output: str | None) -> int:
    """--check-update [FILE]: print the update check result as JSON and exit."""
    current = installed_version()
    result = check_latest_release(current, manual=True)
    payload = {
        "status": result.status,
        "current_version": current,
        "latest_version": result.release.version if result.release else None,
        "message": result.message,
        "installed_copy": is_installed_copy(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "setup_asset": result.release.setup.name if result.release and result.release.setup else None,
        "setup_size": result.release.setup.size if result.release and result.release.setup else None,
        "checksums_asset": result.release.checksums.name if result.release and result.release.checksums else None,
    }
    try:
        import certifi
        payload["certifi"] = bool(Path(certifi.where()).is_file())
    except Exception:
        payload["certifi"] = False
    text = json.dumps(payload, indent=2)
    if output:
        Path(output).write_text(text + "\n", encoding="utf-8")
    try:
        if sys.stdout is not None:
            print(text)
    except Exception:
        pass
    return 0 if result.ok else 2
