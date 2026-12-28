"""Offline tests for the Copper Cue visual theme and window rendering."""

from PySide6.QtGui import QColor, QPalette

from vmix_youtube_uploader.config import Settings
from vmix_youtube_uploader.models import Recording, Status
from vmix_youtube_uploader.theme import (
    PALETTE,
    CopperCueStyle,
    apply_dark_titlebar,
    apply_theme,
    build_palette,
    build_stylesheet,
    status_color,
    transcript_color,
)
from vmix_youtube_uploader.ui import DriveFolderDialog, QueueWindow, ReviewWindow, SettingsWindow


def _sample_record(**overrides) -> Recording:
    base = dict(
        id=1,
        path=r"C:\Recordings\2026-12-28-program-talk.mp4",
        identity="dev:1:1",
        size=420_000_000,
        mtime_ns=1_735_400_000_000_000_000,
        detected_at="2026-12-28T20:00:00+00:00",
        completed_at="2026-12-28T20:01:00+00:00",
        status=Status.READY,
        title="2026-12-28 Program Talk",
        description="Recorded live in vMix.",
        privacy="private",
        deferred=False,
        hidden=False,
        available=True,
        approved=False,
        bytes_uploaded=0,
        youtube_id=None,
        youtube_url=None,
        error=None,
        retry_count=0,
        fingerprint="abc123",
        created_at="2026-12-28T20:00:00+00:00",
        updated_at="2026-12-28T20:01:00+00:00",
        source="vmix",
        vmix_state="stopped",
    )
    base.update(overrides)
    return Recording(**base)


def test_copper_cue_palette_tokens_match_spec():
    assert PALETTE["canvas"] == "#0E1013"
    assert PALETTE["base"] == "#16191E"
    assert PALETTE["surface"] == "#20242B"
    assert PALETTE["surface_raised"] == "#2B303A"
    assert PALETTE["border"] == "#3A404B"
    assert PALETTE["border_strong"] == "#4A5160"
    assert PALETTE["accent"] == "#E07A38"
    assert PALETTE["accent_hover"] == "#F3985B"
    assert PALETTE["accent_pressed"] == "#C4632A"
    assert PALETTE["text_primary"] == "#F4F2EE"
    assert PALETTE["text_secondary"] == "#969CA6"
    assert PALETTE["on_accent"] == "#0E1013"
    assert PALETTE["success"] == "#7EAE86"
    assert PALETTE["warning"] == "#E0A24A"
    assert PALETTE["danger"] == "#D4655A"
    assert PALETTE["info"] == "#8A9BAA"
    assert PALETTE["live"] == "#E07A38"


def test_build_palette_and_stylesheet_contain_copper_cue_tokens():
    palette = build_palette()
    assert palette.color(QPalette.ColorRole.Window) == QColor("#16191E")
    assert palette.color(QPalette.ColorRole.Base) == QColor("#0E1013")
    assert palette.color(QPalette.ColorRole.Highlight) == QColor("#E07A38")
    assert palette.color(QPalette.ColorRole.HighlightedText) == QColor("#0E1013")
    assert palette.color(QPalette.ColorRole.WindowText) == QColor("#F4F2EE")

    qss = build_stylesheet()
    for token in ("#0E1013", "#16191E", "#20242B", "#E07A38", "#F3985B", "#C4632A", "#F4F2EE", "#D4655A"):
        assert token in qss
    assert 'QPushButton[variant="primary"]' in qss
    assert 'QPushButton[variant="danger"]' in qss
    assert "QProgressBar::chunk" in qss
    assert "QTabBar::tab:selected" in qss


def test_semantic_status_and_transcript_colors():
    assert status_color(_sample_record(status=Status.UPLOADED)) == QColor(PALETTE["success"])
    assert status_color(_sample_record(status=Status.UPLOADING)) == QColor(PALETTE["live"])
    assert status_color(_sample_record(status=Status.FAILED)) == QColor(PALETTE["danger"])
    assert status_color(_sample_record(vmix_state="interrupted")) == QColor(PALETTE["warning"])
    assert status_color(_sample_record(status=Status.SKIPPED)) == QColor(PALETTE["text_secondary"])

    assert transcript_color(_sample_record(transcription_status="transcribing")) == QColor(PALETTE["live"])
    assert transcript_color(_sample_record(transcription_status="completed", drive_status="uploaded")) == QColor(PALETTE["success"])
    assert transcript_color(_sample_record(transcription_status="completed", drive_status="failed")) == QColor(PALETTE["warning"])
    assert transcript_color(_sample_record(transcription_status="pending")) == QColor(PALETTE["info"])
    assert transcript_color(_sample_record(transcription_status="failed")) == QColor(PALETTE["danger"])


def test_apply_theme_and_render_all_windows(app):
    apply_theme(app)
    assert isinstance(getattr(app, "_copper_cue_style", None), CopperCueStyle)
    assert app.palette().color(QPalette.ColorRole.Window) == QColor("#16191E")
    assert "#E07A38" in app.styleSheet()

    queue = QueueWindow()
    review = ReviewWindow(_sample_record(transcription_status="transcribing", transcription_progress=0.42))
    settings = SettingsWindow(Settings(drive_folder_id="f1", drive_folder_name="Talk Transcripts"))
    drive_dialog = DriveFolderDialog()
    try:
        queue.update_records([
            _sample_record(id=1, status=Status.UPLOADING, bytes_uploaded=210_000_000),
            _sample_record(id=2, status=Status.READY, transcription_status="transcribing", transcription_progress=0.42),
            _sample_record(id=3, status=Status.UPLOADED, youtube_url="https://youtu.be/abc123", transcription_status="completed", drive_status="uploaded"),
            _sample_record(id=4, status=Status.WAITING, vmix_state="interrupted"),
            _sample_record(id=5, status=Status.FAILED, transcription_status="failed", error="Network error"),
        ])
        assert queue.review_button.property("variant") == "primary"
        assert review.upload.property("variant") == "primary"
        assert review.skip.property("variant") == "danger"
        assert settings.youtube_connect.property("variant") == "primary"
        assert settings.youtube_disconnect.property("variant") == "danger"
        assert drive_dialog.select_button.property("variant") == "primary"
        assert queue.table.alternatingRowColors() is True

        for win in (queue, review, settings, drive_dialog):
            win.show()
            app.processEvents()
            pixmap = win.grab()
            assert not pixmap.isNull()
            assert pixmap.width() > 100
            assert pixmap.height() > 100
            # Safe no-op under offscreen platform.
            assert apply_dark_titlebar(win) is False
    finally:
        for win in (queue, review, settings, drive_dialog):
            win.close()
            win.deleteLater()
