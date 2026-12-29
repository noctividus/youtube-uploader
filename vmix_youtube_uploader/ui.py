"""Minimal settings, queue, and single-record review windows."""

from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import Qt, Signal, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QFrame, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QProgressBar, QPushButton, QScrollArea, QSpinBox, QTableWidget,
    QTabWidget, QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)

from .config import DEFAULT_TRANSCRIPTION_MODEL, Settings, WebhookEndpoint, WEBHOOK_EVENTS
from .drive import date_subfolder_name
from .formats import EXTENSION_CHOICES
from .models import Recording, Status
from .theme import PALETTE, set_button_variant, set_widget_role, status_color, transcript_color


def size_text(size: int) -> str:
    return f"{size / (1024 ** 2):,.1f} MiB"


def local_time(value: str) -> str:
    return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def format_transcription_status(record: Recording) -> tuple[str, float]:
    """Return (display text, sort value) for a recording's transcription & Drive state."""
    status = record.transcription_status
    if status == "transcribing":
        pct = min(100, max(0, int(round(record.transcription_progress * 100))))
        return f"Transcribing {pct}%", 100.0 + pct
    if status == "pending":
        if record.transcription_due_at:
            try:
                due = datetime.fromisoformat(record.transcription_due_at)
                remaining = (due - datetime.now(timezone.utc)).total_seconds()
                if remaining > 60:
                    mins = max(1, int(round(remaining / 60)))
                    return f"Scheduled ({mins}m)", 50.0
                if remaining > 0:
                    return "Scheduled (<1m)", 55.0
            except ValueError:
                pass
        return "Scheduled (due)", 60.0
    if status == "completed":
        if record.drive_status == "uploading":
            return "Drive Uploading…", 250.0
        if record.drive_status == "uploaded":
            return "Drive Uploaded", 300.0
        if record.drive_status == "failed":
            return "Transcribed (Drive failed)", 210.0
        return "Transcribed", 200.0
    if status == "failed":
        return "Failed", 10.0
    return "—", 0.0


class DriveFolderDialog(QDialog):
    """Browse and select a destination folder in the connected Google Drive account."""

    browse_requested = Signal(object)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("Choose Google Drive Folder")
        self.resize(520, 440)
        self.selected_folder: tuple[str, str] | None = None
        self.stack: list[tuple[str, str]] = [("root", "My Drive")]
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        nav = QHBoxLayout()
        self.up_button = QPushButton("Up")
        self.up_button.setEnabled(False)
        self.up_button.clicked.connect(self.go_up)
        nav.addWidget(self.up_button)
        self.path_label = QLabel("My Drive")
        self.path_label.setTextFormat(Qt.TextFormat.PlainText)
        set_widget_role(self.path_label, "mono")
        nav.addWidget(self.path_label, 1)
        layout.addLayout(nav)

        search_row = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search folders by name…")
        self.search_input.returnPressed.connect(self.run_search)
        search_row.addWidget(self.search_input)
        self.search_button = QPushButton("Search")
        self.search_button.clicked.connect(self.run_search)
        search_row.addWidget(self.search_button)
        layout.addLayout(search_row)

        self.status_label = QLabel("Loading folders…")
        self.status_label.setWordWrap(True)
        set_widget_role(self.status_label, "muted")
        layout.addWidget(self.status_label)

        self.list_widget = QListWidget()
        self.list_widget.itemDoubleClicked.connect(self.enter_folder)
        self.list_widget.itemSelectionChanged.connect(self.update_buttons)
        layout.addWidget(self.list_widget)

        buttons = QHBoxLayout()
        self.open_button = QPushButton("Open")
        self.open_button.setEnabled(False)
        self.open_button.clicked.connect(self.open_selected)
        buttons.addWidget(self.open_button)
        buttons.addStretch()
        self.select_button = QPushButton("Select Folder")
        set_button_variant(self.select_button, "primary")
        self.select_button.clicked.connect(self.choose_folder)
        buttons.addWidget(self.select_button)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)

    def load_current(self, query: str = "") -> None:
        parent_id, _ = self.stack[-1]
        self.status_label.setText("Loading folders…")
        self.list_widget.clear()
        self.up_button.setEnabled(len(self.stack) > 1 or bool(query))
        self.path_label.setText(f"Search: {query}" if query else " / ".join(name for _, name in self.stack))
        self.browse_requested.emit((parent_id, query))

    def run_search(self) -> None:
        self.load_current(self.search_input.text().strip())

    def go_up(self) -> None:
        if self.search_input.text().strip():
            self.search_input.clear()
            self.load_current()
            return
        if len(self.stack) > 1:
            self.stack.pop()
            self.load_current()

    def enter_folder(self, item: QListWidgetItem) -> None:
        folder_id = item.data(Qt.ItemDataRole.UserRole)
        folder_name = item.text()
        if folder_id:
            self.search_input.clear()
            self.stack.append((folder_id, folder_name))
            self.load_current()

    def open_selected(self) -> None:
        item = self.list_widget.currentItem()
        if item:
            self.enter_folder(item)

    def update_buttons(self) -> None:
        self.open_button.setEnabled(self.list_widget.currentItem() is not None)

    def receive_folders(self, payload: dict) -> None:
        error = payload.get("error") or ""
        if error:
            self.status_label.setText(error)
            return
        folders = payload.get("folders") or []
        self.list_widget.clear()
        for folder in folders:
            item = QListWidgetItem(folder["name"])
            item.setData(Qt.ItemDataRole.UserRole, folder["id"])
            self.list_widget.addItem(item)
        if folders:
            self.status_label.setText(f"{len(folders)} folder(s). Double-click to open, or click Select Folder.")
        else:
            self.status_label.setText("No subfolders here. Click Select Folder to use the current folder.")
        self.update_buttons()

    def choose_folder(self) -> None:
        item = self.list_widget.currentItem()
        if item is not None:
            self.selected_folder = (item.data(Qt.ItemDataRole.UserRole), item.text())
        else:
            self.selected_folder = self.stack[-1]
        self.accept()


class WebhookEditor(QGroupBox):
    remove_requested = Signal(object)

    def __init__(self, endpoint: WebhookEndpoint | None = None):
        super().__init__("Webhook endpoint")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)
        row = QHBoxLayout()
        self.url = QLineEdit(endpoint.url if endpoint else "")
        self.url.setPlaceholderText("https://example.com/webhook")
        self.url.setAccessibleName("Webhook endpoint URL")
        row.addWidget(QLabel("Endpoint"))
        row.addWidget(self.url)
        remove = QPushButton("Remove")
        set_button_variant(remove, "danger")
        remove.clicked.connect(lambda: self.remove_requested.emit(self))
        row.addWidget(remove)
        layout.addLayout(row)
        self.header_rows = []
        self.headers_layout = QVBoxLayout()
        layout.addLayout(self.headers_layout)
        for name, value in (endpoint.headers.items() if endpoint else []):
            self.add_header(name, value)
        add_header = QPushButton("Add authentication header")
        add_header.clicked.connect(lambda: self.add_header())
        layout.addWidget(add_header)
        layout.addWidget(QLabel("Call when:"))
        grid = QGridLayout()
        self.events: dict[str, QCheckBox] = {}
        for index, (event, label) in enumerate(WEBHOOK_EVENTS.items()):
            checkbox = QCheckBox(label)
            checkbox.setChecked(bool(endpoint and event in endpoint.events))
            self.events[event] = checkbox
            grid.addWidget(checkbox, index // 2, index % 2)
        layout.addLayout(grid)

    def value(self) -> WebhookEndpoint:
        names = [name.text().strip().lower() for _, name, _ in self.header_rows]
        if len(set(names)) != len(names):
            raise ValueError("Webhook: header names must be unique.")
        return WebhookEndpoint(self.url.text().strip(), [
            event for event, checkbox in self.events.items() if checkbox.isChecked()
        ], {name.text().strip(): value.text() for _, name, value in self.header_rows})

    def add_header(self, name="", value=""):
        container = QWidget()
        row = QHBoxLayout(container)
        header_name, header_value = QLineEdit(name), QLineEdit(value)
        header_name.setPlaceholderText("Authorization or X-API-Key")
        header_value.setPlaceholderText("Bearer your-token or API key")
        header_value.setEchoMode(QLineEdit.EchoMode.Password)
        row.addWidget(header_name)
        row.addWidget(header_value)
        remove = QPushButton("Remove header")
        set_button_variant(remove, "danger")
        row.addWidget(remove)
        entry = (container, header_name, header_value)
        self.header_rows.append(entry)
        self.headers_layout.addWidget(container)
        def remove_header():
            self.header_rows.remove(entry)
            container.deleteLater()
        remove.clicked.connect(remove_header)


class SettingsWindow(QDialog):
    saved = Signal(object)
    vmix_test_requested = Signal(str)
    youtube_requested = Signal(object)
    drive_folders_requested = Signal(object)
    check_updates_requested = Signal()

    def __init__(self, settings: Settings):
        super().__init__()
        self.setWindowTitle("Settings - vMix YouTube Uploader")
        self.resize(720, 720)
        self._drive_folder_id = settings.drive_folder_id
        self._drive_folder_name = settings.drive_folder_name
        self._drive_dialog: DriveFolderDialog | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)

        files = QWidget()
        files_layout = QVBoxLayout(files)
        files_layout.setContentsMargins(14, 14, 14, 14)
        files_layout.setSpacing(10)
        self.tabs.addTab(files, "Files")
        files_layout.addWidget(QLabel("Recording folders (files directly in these folders):"))
        files_mode_note = QLabel("Folder and extension settings apply only when the vMix trigger is disabled.")
        files_mode_note.setWordWrap(True)
        set_widget_role(files_mode_note, "muted")
        files_layout.addWidget(files_mode_note)
        self.directories = QListWidget()
        self.directories.addItems(settings.directories)
        files_layout.addWidget(self.directories)
        buttons = QHBoxLayout()
        add = QPushButton("Add folder…")
        add.clicked.connect(self.add_folder)
        remove = QPushButton("Remove selected folder")
        set_button_variant(remove, "danger")
        remove.clicked.connect(lambda: self.directories.takeItem(self.directories.currentRow()))
        buttons.addWidget(add)
        buttons.addWidget(remove)
        files_layout.addLayout(buttons)
        filters = QGroupBox("File Extension Filter")
        filters.setToolTip("Choose which new files to detect. Existing queue entries are kept. Uncheck all to stop discovering new files.")
        grid = QGridLayout(filters)
        self.extension_checkboxes: dict[str, QCheckBox] = {}
        for index, extension in enumerate(EXTENSION_CHOICES):
            checkbox = QCheckBox(extension if extension != ".mkv" else ".mkv (additional)")
            checkbox.setChecked(extension in settings.file_extensions)
            if extension == ".mkv":
                checkbox.setToolTip("Retained from the original recording filter; not explicitly listed on YouTube's supported-format page.")
            self.extension_checkboxes[extension] = checkbox
            grid.addWidget(checkbox, index // 4, index % 4)
        files_layout.addWidget(filters)

        triggers = QWidget()
        triggers_layout = QVBoxLayout(triggers)
        triggers_layout.setContentsMargins(14, 14, 14, 14)
        triggers_layout.setSpacing(10)
        self.tabs.addTab(triggers, "Triggers")
        stability_group = QGroupBox("Stability Trigger")
        form = QFormLayout(stability_group)
        self.stability = QSpinBox()
        self.stability.setRange(1, 86400)
        self.stability.setSuffix(" seconds")
        self.stability.setValue(settings.stability_seconds)
        form.addRow("File stability period", self.stability)
        self.periodic = QCheckBox("Scan periodically to recover missed events")
        self.periodic.setChecked(settings.periodic_scan)
        form.addRow(self.periodic)
        self.interval = QSpinBox()
        self.interval.setRange(1, 86400)
        self.interval.setSuffix(" seconds")
        self.interval.setValue(settings.scan_seconds)
        form.addRow("Scan interval", self.interval)
        triggers_layout.addWidget(stability_group)
        vmix = QGroupBox("vMix")
        vmix_layout = QFormLayout(vmix)
        self.vmix_enabled = QCheckBox("Use vMix recording events instead of folder monitoring")
        self.vmix_enabled.setChecked(settings.vmix_enabled)
        vmix_layout.addRow(self.vmix_enabled)
        self.vmix_url = QLineEdit(settings.vmix_url)
        vmix_layout.addRow("API URL", self.vmix_url)
        self.vmix_poll = QSpinBox()
        self.vmix_poll.setRange(1, 60)
        self.vmix_poll.setSuffix(" seconds")
        self.vmix_poll.setValue(settings.vmix_poll_seconds)
        vmix_layout.addRow("Poll interval", self.vmix_poll)
        self.vmix_connection = QLabel("Waiting for connection status…")
        self.vmix_connection.setWordWrap(True)
        vmix_layout.addRow("Status", self.vmix_connection)
        self.vmix_test = QPushButton("Test connection")
        self.vmix_test.clicked.connect(self.test_vmix)
        vmix_layout.addRow(self.vmix_test)
        self.vmix_test_status = QLabel()
        self.vmix_test_status.setWordWrap(True)
        vmix_layout.addRow(self.vmix_test_status)
        vmix_note = QLabel("Recording starts add the primary recording to the queue. Recording stops open its upload window. No watched folder or stability timer is needed; the API must provide a filename accessible on this computer.")
        vmix_note.setWordWrap(True)
        set_widget_role(vmix_note, "muted")
        vmix_layout.addRow(vmix_note)
        self.vmix_enabled.toggled.connect(lambda enabled: stability_group.setEnabled(not enabled))
        stability_group.setEnabled(not settings.vmix_enabled)
        triggers_layout.addWidget(vmix)
        triggers_layout.addStretch()

        webhooks = QWidget()
        webhooks_layout = QVBoxLayout(webhooks)
        webhooks_layout.setContentsMargins(14, 14, 14, 14)
        webhooks_layout.setSpacing(10)
        self.tabs.addTab(webhooks, "Webhooks")
        webhook_note = QLabel("Send JSON event notifications to your endpoints. Add headers such as Authorization: Bearer your-token or X-API-Key. Header values are encrypted for your Windows account when you Save. Use HTTPS for remote endpoints.")
        webhook_note.setWordWrap(True)
        set_widget_role(webhook_note, "muted")
        webhooks_layout.addWidget(webhook_note)
        self.webhook_status = QLabel()
        self.webhook_status.setWordWrap(True)
        webhooks_layout.addWidget(self.webhook_status)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        self.webhook_layout = QVBoxLayout(container)
        self.webhook_layout.addStretch()
        scroll.setWidget(container)
        webhooks_layout.addWidget(scroll)
        self.webhook_editors: list[WebhookEditor] = []
        for endpoint in settings.webhooks:
            self.add_webhook(endpoint)
        self.add_webhook_button = QPushButton("Add")
        self.add_webhook_button.clicked.connect(lambda: self.add_webhook())
        webhooks_layout.addWidget(self.add_webhook_button)

        general = QWidget()
        general_layout = QVBoxLayout(general)
        general_layout.setContentsMargins(14, 14, 14, 14)
        general_layout.setSpacing(10)
        self.tabs.addTab(general, "General")
        form = QFormLayout()
        self.notifications = QCheckBox("Show tray notifications")
        self.notifications.setChecked(settings.notifications)
        form.addRow(self.notifications)
        self.description = QTextEdit(settings.description)
        self.description.setAcceptRichText(False)
        self.description.setMaximumHeight(95)
        form.addRow("Default description", self.description)
        general_layout.addLayout(form)

        updates_group = QGroupBox("Updates")
        updates_form = QFormLayout(updates_group)
        self.auto_check_updates = QCheckBox("Automatically check for updates")
        self.auto_check_updates.setChecked(settings.auto_check_updates)
        self.auto_check_updates.setToolTip("Checks GitHub Releases shortly after startup and every 24 hours. "
                                           "Updates are never installed without your confirmation.")
        updates_form.addRow(self.auto_check_updates)
        from .updater import installed_version
        self.update_version_label = QLabel(installed_version())
        updates_form.addRow("Current version", self.update_version_label)
        self.update_status_label = QLabel("Last checked: Never")
        self.update_status_label.setWordWrap(True)
        set_widget_role(self.update_status_label, "muted")
        updates_form.addRow(self.update_status_label)
        self.check_updates_button = QPushButton("Check for updates now")
        self.check_updates_button.clicked.connect(self.check_updates_requested.emit)
        updates_row = QHBoxLayout()
        updates_row.addWidget(self.check_updates_button)
        updates_row.addStretch()
        updates_form.addRow(updates_row)
        general_layout.addWidget(updates_group)
        general_layout.addStretch()

        youtube_tab = QWidget()
        youtube_form = QFormLayout(youtube_tab)
        youtube_form.setContentsMargins(14, 14, 14, 14)
        youtube_form.setSpacing(10)
        self.tabs.addTab(youtube_tab, "YouTube")
        note = QLabel("Enable YouTube Data API v3 and Google Drive API in your Google Cloud project, then download an OAuth client JSON for a Desktop app. Import it here and connect your account. Connection changes take effect immediately.")
        note.setWordWrap(True)
        set_widget_role(note, "muted")
        youtube_form.addRow(note)
        self.youtube_channel = QLabel("Not connected")
        self.youtube_channel.setTextFormat(Qt.TextFormat.PlainText)
        self.youtube_channel.setWordWrap(True)
        youtube_form.addRow("Channel", self.youtube_channel)
        self.youtube_message = QLabel()
        self.youtube_message.setTextFormat(Qt.TextFormat.PlainText)
        self.youtube_message.setWordWrap(True)
        youtube_form.addRow(self.youtube_message)
        self.youtube_import = QPushButton("Import OAuth client JSON…")
        self.youtube_import.clicked.connect(self.import_youtube_client)
        youtube_form.addRow(self.youtube_import)
        self.youtube_connect = QPushButton("Connect / Refresh channel")
        set_button_variant(self.youtube_connect, "primary")
        self.youtube_connect.clicked.connect(lambda: self.youtube_requested.emit(("connect", None)))
        youtube_form.addRow(self.youtube_connect)
        self.youtube_disconnect = QPushButton("Disconnect")
        set_button_variant(self.youtube_disconnect, "danger")
        self.youtube_disconnect.clicked.connect(lambda: self.youtube_requested.emit(("disconnect", None)))
        youtube_form.addRow(self.youtube_disconnect)
        privacy_note = QLabel("Uploads default to Private. You confirm the channel, title, description and privacy before each upload. Unverified Google API projects may be restricted to private uploads.")
        privacy_note.setWordWrap(True)
        set_widget_role(privacy_note, "muted")
        youtube_form.addRow(privacy_note)

        transcription_tab = QWidget()
        transcription_layout = QVBoxLayout(transcription_tab)
        transcription_layout.setContentsMargins(14, 14, 14, 14)
        transcription_layout.setSpacing(12)
        self.tabs.addTab(transcription_tab, "Transcription && Drive")
        whisper_group = QGroupBox("Local GPU Transcription (faster-whisper)")
        whisper_form = QFormLayout(whisper_group)
        self.transcription_enabled = QCheckBox("Automatically transcribe completed recordings")
        self.transcription_enabled.setChecked(settings.transcription_enabled)
        whisper_form.addRow(self.transcription_enabled)
        self.transcription_delay = QSpinBox()
        self.transcription_delay.setRange(0, 1440)
        self.transcription_delay.setSuffix(" minutes")
        self.transcription_delay.setValue(settings.transcription_delay_minutes)
        whisper_form.addRow("Delay after recording finishes", self.transcription_delay)
        self.transcription_model = QComboBox()
        self.transcription_model.setEditable(True)
        self.transcription_model.addItems([DEFAULT_TRANSCRIPTION_MODEL, "large-v3", "medium", "small", "base"])
        self.transcription_model.setCurrentText(settings.transcription_model)
        whisper_form.addRow("Whisper model", self.transcription_model)
        self.transcription_language = QLineEdit(settings.transcription_language)
        self.transcription_language.setPlaceholderText("Auto-detect (or e.g. en)")
        whisper_form.addRow("Language (optional)", self.transcription_language)
        whisper_note = QLabel("Uses the host GPU (CUDA float16) with automatic CPU fallback. Writes .txt, .srt, and .words.json next to each recording without modifying the source video.")
        whisper_note.setWordWrap(True)
        set_widget_role(whisper_note, "muted")
        whisper_form.addRow(whisper_note)
        transcription_layout.addWidget(whisper_group)

        drive_group = QGroupBox("Google Drive Transcript Upload")
        drive_form = QFormLayout(drive_group)
        self.drive_folder_label = QLabel()
        self.drive_folder_label.setTextFormat(Qt.TextFormat.PlainText)
        self.drive_folder_label.setWordWrap(True)
        drive_form.addRow("Destination folder", self.drive_folder_label)
        drive_buttons = QHBoxLayout()
        self.drive_browse_button = QPushButton("Browse Google Drive…")
        set_button_variant(self.drive_browse_button, "primary")
        self.drive_browse_button.clicked.connect(self.browse_drive_folder)
        drive_buttons.addWidget(self.drive_browse_button)
        self.drive_clear_button = QPushButton("Clear")
        self.drive_clear_button.clicked.connect(self.clear_drive_folder)
        drive_buttons.addWidget(self.drive_clear_button)
        drive_buttons.addStretch()
        drive_form.addRow(drive_buttons)
        self.drive_preview_label = QLabel()
        self.drive_preview_label.setTextFormat(Qt.TextFormat.PlainText)
        self.drive_preview_label.setWordWrap(True)
        set_widget_role(self.drive_preview_label, "mono")
        drive_form.addRow("Subfolder format", self.drive_preview_label)
        self.drive_scope_notice = QLabel()
        self.drive_scope_notice.setWordWrap(True)
        set_widget_role(self.drive_scope_notice, "warning")
        drive_form.addRow(self.drive_scope_notice)
        drive_note = QLabel("As soon as you approve an upload and its transcript is ready, the .txt, .srt, and .words.json files are uploaded into a dated subfolder inside the selected Google Drive folder, at the same time as the YouTube upload.")
        drive_note.setWordWrap(True)
        set_widget_role(drive_note, "muted")
        drive_form.addRow(drive_note)
        transcription_layout.addWidget(drive_group)
        transcription_layout.addStretch()
        self._update_drive_labels()

        self.set_youtube_state({})
        self.validation_error = QLabel()
        self.validation_error.setWordWrap(True)
        set_widget_role(self.validation_error, "error")
        layout.addWidget(self.validation_error)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        save_button = self.buttons.button(QDialogButtonBox.StandardButton.Save)
        if save_button is not None:
            set_button_variant(save_button, "primary")
        self.buttons.accepted.connect(self.save)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def _update_drive_labels(self) -> None:
        sample = date_subfolder_name()
        if self._drive_folder_id:
            name = self._drive_folder_name or self._drive_folder_id
            self.drive_folder_label.setText(name)
            self.drive_preview_label.setText(f"{name}/{sample}")
            self.drive_clear_button.setEnabled(True)
        else:
            self.drive_folder_label.setText("Not selected (transcripts stay local only)")
            self.drive_preview_label.setText(f"<Selected Folder>/{sample}")
            self.drive_clear_button.setEnabled(False)

    def browse_drive_folder(self) -> None:
        dialog = DriveFolderDialog(self)
        dialog.browse_requested.connect(self.drive_folders_requested.emit)
        self._drive_dialog = dialog
        dialog.load_current()
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.selected_folder:
            self._drive_folder_id, self._drive_folder_name = dialog.selected_folder
            self._update_drive_labels()
        self._drive_dialog = None

    def receive_drive_folders(self, payload: dict) -> None:
        if self._drive_dialog is not None:
            self._drive_dialog.receive_folders(payload)

    def clear_drive_folder(self) -> None:
        self._drive_folder_id = ""
        self._drive_folder_name = ""
        self._update_drive_labels()

    def add_webhook(self, endpoint: WebhookEndpoint | None = None) -> None:
        editor = WebhookEditor(endpoint)
        editor.remove_requested.connect(self.remove_webhook)
        self.webhook_editors.append(editor)
        self.webhook_layout.insertWidget(self.webhook_layout.count() - 1, editor)

    def import_youtube_client(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose Desktop OAuth client", "", "JSON files (*.json)")
        if path:
            self.youtube_requested.emit(("import", path))

    def set_youtube_state(self, state):
        connected, busy = state.get("connected", False), state.get("busy", False)
        drive_connected = state.get("drive_connected", False)
        self.youtube_channel.setText(f"{state.get('channel_name', '')}\n{state.get('channel_id', '')}" if connected else "Not connected")
        self.youtube_message.setText(state.get("message", "Import your Desktop OAuth client to get started."))
        self.youtube_import.setEnabled(not busy)
        self.youtube_connect.setEnabled(not busy and state.get("imported", False))
        self.youtube_disconnect.setEnabled(not busy and connected)
        self.drive_browse_button.setEnabled(not busy and connected and drive_connected)
        if connected and not drive_connected:
            self.drive_scope_notice.setText("Reconnect your Google account in the YouTube tab to grant Google Drive permission.")
            self.drive_scope_notice.setVisible(True)
        elif not connected:
            self.drive_scope_notice.setText("Connect your Google account in the YouTube tab to browse Google Drive folders.")
            self.drive_scope_notice.setVisible(True)
        else:
            self.drive_scope_notice.clear()
            self.drive_scope_notice.setVisible(False)

    def remove_webhook(self, editor: WebhookEditor) -> None:
        self.webhook_editors.remove(editor)
        self.webhook_layout.removeWidget(editor)
        editor.deleteLater()

    def add_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Choose recording folder")
        if path and not self.directories.findItems(path, Qt.MatchFlag.MatchFixedString):
            self.directories.addItem(str(Path(path)))

    def settings_value(self) -> Settings:
        return Settings(
            directories=[self.directories.item(i).text() for i in range(self.directories.count())],
            stability_seconds=self.stability.value(), scan_seconds=self.interval.value(),
            periodic_scan=self.periodic.isChecked(), notifications=self.notifications.isChecked(),
            description=self.description.toPlainText(),
            file_extensions=[extension for extension, checkbox in self.extension_checkboxes.items()
                             if checkbox.isChecked()],
            webhooks=[editor.value() for editor in self.webhook_editors],
            vmix_enabled=self.vmix_enabled.isChecked(),
            vmix_url=self.vmix_url.text().strip(),
            vmix_poll_seconds=self.vmix_poll.value(),
            transcription_enabled=self.transcription_enabled.isChecked(),
            transcription_delay_minutes=self.transcription_delay.value(),
            transcription_model=self.transcription_model.currentText().strip(),
            transcription_language=self.transcription_language.text().strip(),
            drive_folder_id=self._drive_folder_id,
            drive_folder_name=self._drive_folder_name,
            auto_check_updates=self.auto_check_updates.isChecked(),
        )

    def save(self) -> None:
        try:
            settings = self.settings_value()
            settings.validate()
        except ValueError as exc:
            self.validation_error.setText(str(exc))
            if str(exc).startswith("Webhook"):
                self.tabs.setCurrentIndex(2)
            return
        self.validation_error.clear()
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
        self.saved.emit(settings)

    def save_failed(self) -> None:
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(True)

    def test_vmix(self) -> None:
        self.vmix_test.setEnabled(False)
        self.vmix_test_status.setText("Testing…")
        self.vmix_test_requested.emit(self.vmix_url.text().strip())

    def show_vmix_test_result(self, message: str) -> None:
        self.vmix_test.setEnabled(True)
        self.vmix_test_status.setText(message)


class SortableItem(QTableWidgetItem):
    def __init__(self, text: str, sort_value: str | int | float):
        super().__init__(text)
        self.sort_value = sort_value

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, SortableItem):
            return self.sort_value < other.sort_value
        return super().__lt__(other)


class QueueWindow(QWidget):
    review_requested = Signal(int)
    settings_requested = Signal()
    scan_requested = Signal()
    add_video_requested = Signal(str)
    mark_finished_requested = Signal(int)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Upload Queue - vMix YouTube Uploader")
        self.resize(1280, 540)
        self.records: dict[int, Recording] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        self.summary = QLabel("Starting monitoring…")
        set_widget_role(self.summary, "title")
        header = QHBoxLayout()
        header.setSpacing(10)
        header.addWidget(self.summary)
        header.addStretch()
        self.settings_button = QPushButton("Settings")
        self.settings_button.clicked.connect(self.settings_requested.emit)
        header.addWidget(self.settings_button)
        layout.addLayout(header)
        self.transfer = QLabel()
        self.transfer.setTextFormat(Qt.TextFormat.PlainText)
        self.transfer.setWordWrap(True)
        set_widget_role(self.transfer, "muted")
        layout.addWidget(self.transfer)

        self.transcription_panel = QFrame()
        set_widget_role(self.transcription_panel, "card")
        t_row = QHBoxLayout(self.transcription_panel)
        t_row.setContentsMargins(12, 10, 12, 10)
        t_row.setSpacing(12)
        self.transcription_label = QLabel()
        self.transcription_label.setTextFormat(Qt.TextFormat.PlainText)
        set_widget_role(self.transcription_label, "live")
        self.transcription_bar = QProgressBar()
        self.transcription_bar.setRange(0, 100)
        self.transcription_bar.setValue(0)
        self.transcription_bar.setTextVisible(False)
        t_row.addWidget(self.transcription_label)
        t_row.addWidget(self.transcription_bar, 1)
        self.transcription_panel.setVisible(False)
        layout.addWidget(self.transcription_panel)

        self.error = QLabel()
        self.error.setWordWrap(True)
        set_widget_role(self.error, "error")
        layout.addWidget(self.error)
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels([
            "FILENAME", "DIRECTORY", "DATE DETECTED", "SIZE", "STATUS", "UPLOAD %", "TRANSCRIPT", "YOUTUBE",
        ])
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(7, QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(7, 195)
        self.table.setSortingEnabled(True)
        self.table.sortItems(2, Qt.SortOrder.DescendingOrder)
        layout.addWidget(self.table)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.add_video_button = QPushButton("Add Video")
        self.add_video_button.setToolTip("Choose a finished video to add to the queue without a recording trigger.")
        self.add_video_button.clicked.connect(self.add_video)
        actions.addWidget(self.add_video_button)
        self.review_button = QPushButton("Upload")
        set_button_variant(self.review_button, "primary")
        self.review_button.setToolTip("Open upload confirmation for the selected file.")
        self.review_button.clicked.connect(self.review)
        actions.addWidget(self.review_button)
        self.mark_finished_button = QPushButton("Mark Finished")
        self.mark_finished_button.setToolTip("Confirm an interrupted vMix recording has stopped and check the file for review.")
        self.mark_finished_button.clicked.connect(self.mark_finished)
        actions.addWidget(self.mark_finished_button)
        actions.addStretch()
        layout.addLayout(actions)
        footer = QLabel("Uploads require confirmation • Double-click a YouTube or Drive link to open it • Closing this window keeps monitoring active")
        set_widget_role(footer, "muted")
        layout.addWidget(footer)
        self.table.itemDoubleClicked.connect(self.open_youtube)
        self.table.itemSelectionChanged.connect(self.update_actions)
        self.table.currentCellChanged.connect(lambda *_: self.update_actions())
        self.update_actions()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.scan_requested.emit()

    def add_video(self) -> None:
        patterns = " ".join(f"*{extension}" for extension in EXTENSION_CHOICES)
        path, _ = QFileDialog.getOpenFileName(self, "Add video to upload queue", "", f"Video files ({patterns})")
        if path:
            self.add_video_requested.emit(path)

    def select_record(self, record_id: int) -> None:
        for row in range(self.table.rowCount()):
            if self.table.item(row, 0).data(Qt.ItemDataRole.UserRole) == record_id:
                self.table.selectRow(row)
                self.table.scrollToItem(self.table.item(row, 0))
                break

    def selected(self) -> Recording | None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return None
        row = rows[0].row()
        if not self.table.item(row, 0):
            return None
        return self.records.get(self.table.item(row, 0).data(Qt.ItemDataRole.UserRole))

    def update_actions(self) -> None:
        record = self.selected()
        self.review_button.setEnabled(record is not None)
        self.mark_finished_button.setEnabled(
            record is not None and record.source == "vmix" and record.vmix_state == "interrupted"
        )

    def set_transcription_progress(self, payload: dict) -> None:
        status = payload.get("status", "")
        record_id = payload.get("recording_id")
        record = self.records.get(record_id)
        name = Path(record.path).name if record and record.path else (record.title if record else "recording")
        if status == "transcribing":
            pct = min(100, max(0, int(round(float(payload.get("progress", 0.0)) * 100))))
            self.transcription_label.setText(f"Transcribing {name} — {pct}%")
            self.transcription_bar.setValue(pct)
            self.transcription_panel.setVisible(True)
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if item and item.data(Qt.ItemDataRole.UserRole) == record_id:
                    t_item = self.table.item(row, 6)
                    if t_item:
                        t_item.setText(f"Transcribing {pct}%")
                        t_item.setForeground(QColor(PALETTE["live"]))
                    break
        else:
            self.transcription_panel.setVisible(False)

    def update_records(self, records: list[Recording]) -> None:
        selected = self.selected()
        self.table.blockSignals(True)
        self.table.setSortingEnabled(False)
        self.table.clearContents()
        self.records = {record.id: record for record in records}
        self.table.setRowCount(len(records))
        active_transcription = None
        for row, record in enumerate(records):
            if record.transcription_status == "transcribing":
                active_transcription = record
            status = str(record.status)
            if record.vmix_state == "recording":
                status = "Recording (vMix)"
            elif record.vmix_state == "interrupted":
                status = "Recording interrupted / stop unconfirmed"
            if not record.available:
                status += " (file unavailable)"
            elif record.deferred and record.status == Status.READY:
                status += " (Later)"
            directory = Path(record.path).parent
            progress = (100.0 if record.status == Status.UPLOADED else
                        min(99.9, max(0.0, 100 * record.bytes_uploaded / record.size)) if record.size and
                        (record.bytes_uploaded or record.status in {Status.APPROVED, Status.UPLOADING}) else -1.0)
            transcript_text, transcript_sort = format_transcription_status(record)
            columns = [
                (Path(record.path).name if record.path else record.title, (Path(record.path).name if record.path else record.title).casefold()),
                ((directory.name or str(directory)) if record.path else "—", (directory.name or str(directory)).casefold()),
                (local_time(record.detected_at), datetime.fromisoformat(record.detected_at).timestamp()),
                (size_text(record.size), record.size),
                (status, status.casefold()),
                (f"{progress:.1f}%" if progress >= 0 else "—", progress),
                (transcript_text, transcript_sort),
                (record.youtube_url or "—", record.youtube_url or ""),
            ]
            tooltip_parts = [record.path] if record.path else []
            if record.error:
                tooltip_parts.append(record.error)
            if record.transcription_error:
                tooltip_parts.append(record.transcription_error)
            if record.drive_error:
                tooltip_parts.append(record.drive_error)
            if record.drive_folder_url:
                tooltip_parts.append(f"Drive: {record.drive_folder_url}")
            tooltip = "\n".join(tooltip_parts)
            for column, (text, sort_value) in enumerate(columns):
                item = SortableItem(text, sort_value)
                item.setToolTip(tooltip)
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, record.id)
                elif column == 4:
                    item.setForeground(status_color(record))
                elif column == 6:
                    item.setForeground(transcript_color(record))
                elif column == 7 and record.youtube_url:
                    item.setForeground(QColor(PALETTE["accent_hover"]))
                self.table.setItem(row, column, item)
        if active_transcription is not None:
            pct = min(100, max(0, int(round(active_transcription.transcription_progress * 100))))
            name = Path(active_transcription.path).name if active_transcription.path else active_transcription.title
            self.transcription_label.setText(f"Transcribing {name} — {pct}%")
            self.transcription_bar.setValue(pct)
            self.transcription_panel.setVisible(True)
        else:
            self.transcription_panel.setVisible(False)
        self.table.setSortingEnabled(True)
        self.table.clearSelection()
        self.table.setCurrentCell(-1, -1)
        if selected:
            for row in range(self.table.rowCount()):
                if self.table.item(row, 0).data(Qt.ItemDataRole.UserRole) == selected.id:
                    self.table.selectRow(row)
                    break
        self.table.blockSignals(False)
        self.update_actions()

    def review(self) -> None:
        record = self.selected()
        if record:
            self.review_requested.emit(record.id)

    def mark_finished(self) -> None:
        record = self.selected()
        if record and record.source == "vmix" and record.vmix_state == "interrupted":
            self.mark_finished_requested.emit(record.id)

    def open_youtube(self, item):
        record = self.selected()
        if not record:
            return
        if item.column() == 7 and record.youtube_url:
            QDesktopServices.openUrl(QUrl(record.youtube_url))
        elif item.column() == 6 and record.drive_folder_url:
            QDesktopServices.openUrl(QUrl(record.drive_folder_url))


class ReviewWindow(QDialog):
    action_requested = Signal(object)
    upload_requested = Signal(object)
    mark_finished_requested = Signal(int)

    def __init__(self, record: Recording):
        super().__init__()
        self.record = record
        self.youtube_state = {}
        self.version_invalid = False
        self.submitting = False
        self.setWindowTitle("Upload recording")
        self.setModal(False)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.resize(640, 520)
        form = QFormLayout(self)
        form.setContentsMargins(16, 16, 16, 16)
        form.setSpacing(10)
        filename = QLabel(Path(record.path).name if record.path else record.title)
        filename.setTextFormat(Qt.TextFormat.PlainText)
        set_widget_role(filename, "section")
        form.addRow("Video", filename)
        path = QLineEdit(record.path)
        path.setReadOnly(True)
        set_widget_role(path, "mono")
        form.addRow("Full path", path)
        form.addRow("File size", QLabel(size_text(record.size)))
        recorded = datetime.fromtimestamp(record.mtime_ns / 1_000_000_000).astimezone()
        form.addRow("Last modified", QLabel(recorded.strftime("%Y-%m-%d %H:%M:%S") if record.mtime_ns else "—"))
        self.title = QLineEdit(record.title)
        form.addRow("Title", self.title)
        self.description = QTextEdit(record.description)
        self.description.setAcceptRichText(False)
        form.addRow("Description", self.description)
        self.privacy = QComboBox()
        self.privacy.addItems(["Private", "Unlisted", "Public"])
        self.privacy.setCurrentText(record.privacy.title())
        form.addRow("Privacy", self.privacy)
        self.channel = QLabel("Connect a channel in Settings → YouTube")
        self.channel.setTextFormat(Qt.TextFormat.PlainText)
        form.addRow("YouTube channel", self.channel)
        self.playlist = QComboBox()
        self.playlist.addItem("None", "")
        form.addRow("Playlist (optional)", self.playlist)

        transcription_box = QWidget()
        t_layout = QVBoxLayout(transcription_box)
        t_layout.setContentsMargins(0, 0, 0, 0)
        self.transcription_status_label = QLabel("—")
        self.transcription_status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.transcription_status_label.setWordWrap(True)
        self.transcription_bar = QProgressBar()
        self.transcription_bar.setRange(0, 100)
        self.transcription_bar.setValue(0)
        self.transcription_bar.setTextVisible(False)
        self.transcription_bar.setVisible(False)
        t_layout.addWidget(self.transcription_status_label)
        t_layout.addWidget(self.transcription_bar)
        form.addRow("Transcription", transcription_box)

        self.duplicate = QCheckBox("I checked YouTube Studio; I understand retrying may create a duplicate.")
        self.duplicate.setVisible(bool(record.upload_ambiguous))
        self.duplicate.toggled.connect(lambda: self.update_upload_enabled())
        form.addRow(self.duplicate)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        set_widget_role(self.notice, "muted")
        form.addRow(self.notice)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.upload = QPushButton("Upload")
        set_button_variant(self.upload, "primary")
        self.upload.clicked.connect(self.submit_upload)
        buttons.addWidget(self.upload)
        self.later = QPushButton("Later")
        self.later.clicked.connect(lambda: self.submit("later"))
        buttons.addWidget(self.later)
        self.skip = QPushButton("Skip")
        set_button_variant(self.skip, "danger")
        self.skip.clicked.connect(lambda: self.submit("skip"))
        buttons.addWidget(self.skip)
        self.mark_finished = QPushButton("Mark Finished")
        self.mark_finished.setToolTip("Confirm this interrupted vMix recording has stopped and check the file for review.")
        self.mark_finished.clicked.connect(self.submit_mark_finished)
        buttons.addWidget(self.mark_finished)
        form.addRow(buttons)
        self.update_record(record)

    def _update_transcription_ui(self, record: Recording) -> None:
        text, _ = format_transcription_status(record)
        if record.transcription_status == "failed" and record.transcription_error:
            text = f"Failed: {record.transcription_error}"
        elif record.drive_status == "failed" and record.drive_error:
            text = f"Transcribed (Drive error: {record.drive_error})"
        self.transcription_status_label.setText(text)
        if record.transcription_status == "transcribing":
            pct = min(100, max(0, int(round(record.transcription_progress * 100))))
            self.transcription_bar.setValue(pct)
            self.transcription_bar.setVisible(True)
        else:
            self.transcription_bar.setVisible(False)

    def set_transcription_progress(self, payload: dict) -> None:
        if payload.get("recording_id") != self.record.id:
            return
        status = payload.get("status", "")
        if status == "transcribing":
            pct = min(100, max(0, int(round(float(payload.get("progress", 0.0)) * 100))))
            self.transcription_status_label.setText(f"Transcribing {pct}%")
            self.transcription_bar.setValue(pct)
            self.transcription_bar.setVisible(True)
        elif status == "completed":
            self.transcription_status_label.setText("Transcribed")
            self.transcription_bar.setVisible(False)
        elif status == "failed":
            self.transcription_status_label.setText(f"Failed: {payload.get('error', '')}")
            self.transcription_bar.setVisible(False)

    def update_record(self, record: Recording) -> None:
        # Keep user edits intact while background readiness checks finish.
        previous = self.record
        if ((previous.identity, previous.size, previous.mtime_ns) != (record.identity, record.size, record.mtime_ns)
                and not (record.source == "vmix" and previous.status in {Status.DETECTING, Status.WAITING})):
            self.notice.setText("The file changed. Close this window and select Upload again after it finishes.")
            self.later.setEnabled(False)
            self.skip.setEnabled(False)
            self.version_invalid = True
            self.upload.setEnabled(False)
            return
        self.record = record
        self._update_transcription_ui(record)
        self.duplicate.setVisible(bool(record.upload_ambiguous))
        self.update_upload_enabled()
        ready = record.available and record.status == Status.READY
        interrupted = record.source == "vmix" and record.vmix_state == "interrupted"
        self.later.setEnabled(ready)
        self.skip.setEnabled(ready)
        self.mark_finished.setVisible(interrupted)
        self.mark_finished.setEnabled(interrupted)
        if record.vmix_state == "recording":
            message = "vMix is recording. Waiting for its recording-stopped event."
        elif record.vmix_state == "interrupted":
            message = "vMix recording completion was not confirmed. Reconnect vMix, or choose Mark Finished if recording has stopped."
        elif record.source == "vmix" and record.vmix_state == "stopped" and not ready:
            message = record.error or "vMix stopped recording. Waiting for the recording file to become accessible."
        elif not record.available:
            message = "The source file is unavailable. Waiting for it to become accessible."
        elif record.status in {Status.WAITING, Status.DETECTING}:
            message = "Checking file completion. You can edit the details while waiting."
        elif not ready:
            message = f"Current status: {record.status}."
        else:
            message = "Choose Upload to send this recording to the channel shown above. Later saves your details."
        self.notice.setText(record.error or message)

    def set_youtube_state(self, state):
        self.youtube_state = state
        self.channel.setText(f"{state.get('channel_name', '')} ({state.get('channel_id', '')})" if state.get("connected")
                             else "Connect a channel in Settings → YouTube")
        selected = self.playlist.currentData()
        self.playlist.clear()
        self.playlist.addItem("None", "")
        for playlist in state.get("playlists", []):
            self.playlist.addItem(playlist["name"], playlist["id"])
        self.playlist.setCurrentIndex(max(0, self.playlist.findData(selected)))
        self.update_upload_enabled()

    def update_upload_enabled(self):
        self.upload.setEnabled(
            bool(self.youtube_state.get("connected")) and not self.youtube_state.get("busy")
            and not self.version_invalid and not self.submitting
            and self.record.status in {Status.READY, Status.FAILED}
            and self.record.vmix_state not in {"recording", "interrupted"}
            and bool(self.record.fingerprint)
            and (not self.record.upload_ambiguous or self.duplicate.isChecked()))

    def submit_upload(self):
        self.submitting = True
        self.update_upload_enabled()
        record = self.record
        self.upload_requested.emit((record.id, (record.identity, record.size, record.mtime_ns, record.fingerprint),
            self.title.text(), self.description.toPlainText(), self.privacy.currentText().lower(),
            self.youtube_state.get("channel_id", ""), self.playlist.currentData(), self.duplicate.isChecked()))

    def submit(self, action: str) -> None:
        if not self.title.text().strip():
            self.notice.setText("Enter a title before saving.")
            return
        self.later.setEnabled(False)
        self.skip.setEnabled(False)
        record = self.record
        self.action_requested.emit((record.id, (record.identity, record.size, record.mtime_ns, record.fingerprint),
                                    action, self.title.text(), self.description.toPlainText(),
                                    self.privacy.currentText().lower()))

    def submit_mark_finished(self) -> None:
        self.mark_finished.setEnabled(False)
        self.mark_finished_requested.emit(self.record.id)

    def failed(self, message: str) -> None:
        self.submitting = False
        self.update_upload_enabled()
        self.notice.setText(message)
        ready = self.record.available and self.record.status == Status.READY
        self.later.setEnabled(ready)
        self.skip.setEnabled(ready)
        self.mark_finished.setEnabled(self.record.source == "vmix" and self.record.vmix_state == "interrupted")
