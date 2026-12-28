"""Copper Cue dark hardware theme for vMix YouTube Uploader (PySide6)."""

from __future__ import annotations

import ctypes
import os
from typing import Final

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPalette, QPen, QPolygonF
from PySide6.QtWidgets import (
    QApplication,
    QProxyStyle,
    QPushButton,
    QStyle,
    QStyleFactory,
    QStyleOption,
    QWidget,
)

from .models import Recording, Status

# Copper Cue exact color tokens (obsidian & graphite surfaces + burnished copper-amber accent).
PALETTE: Final[dict[str, str]] = {
    "canvas": "#0E1013",
    "base": "#16191E",
    "alt_row": "#1B1F26",
    "surface": "#20242B",
    "row_hover": "#252A33",
    "surface_raised": "#2B303A",
    "border": "#3A404B",
    "border_strong": "#4A5160",
    "accent": "#E07A38",
    "accent_hover": "#F3985B",
    "accent_pressed": "#C4632A",
    "accent_muted": "#B86A3A",
    "selection_tint": "rgba(224, 122, 56, 0.16)",
    "cue_dot": "#FFD17A",
    "text_primary": "#F4F2EE",
    "text_secondary": "#969CA6",
    "text_disabled": "#5D636E",
    "text_mono": "#D8DCE2",
    "on_accent": "#0E1013",
    "success": "#7EAE86",
    "warning": "#E0A24A",
    "danger": "#D4655A",
    "info": "#8A9BAA",
    "live": "#E07A38",
}

DWMWA_USE_IMMERSIVE_DARK_MODE: Final[int] = 20
_DWMWA_USE_IMMERSIVE_DARK_MODE_FALLBACK: Final[int] = 19


class CopperCueStyle(QProxyStyle):
    """Fusion-based proxy style that draws crisp vector checkmarks and combo chevrons."""

    def __init__(self) -> None:
        base = QStyleFactory.create("Fusion")
        super().__init__(base)

    def drawPrimitive(
        self,
        element: QStyle.PrimitiveElement,
        option: QStyleOption,
        painter: QPainter,
        widget: QWidget | None = None,
    ) -> None:
        if element == QStyle.PrimitiveElement.PE_IndicatorCheckBox:
            rect = QRectF(option.rect).adjusted(0.5, 0.5, -0.5, -0.5)
            checked = bool(option.state & QStyle.StateFlag.State_On)
            hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
            enabled = bool(option.state & QStyle.StateFlag.State_Enabled)

            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if checked:
                fill = QColor(PALETTE["accent"] if enabled else PALETTE["surface_raised"])
                border = QColor(PALETTE["accent"] if enabled else PALETTE["border"])
            else:
                fill = QColor(PALETTE["canvas"] if enabled else PALETTE["base"])
                border = QColor(
                    PALETTE["accent"]
                    if (hovered and enabled)
                    else (PALETTE["border_strong"] if enabled else PALETTE["border"])
                )
            painter.setBrush(fill)
            painter.setPen(QPen(border, 1.0))
            painter.drawRoundedRect(rect, 4.0, 4.0)

            if checked:
                check_color = QColor(PALETTE["on_accent"] if enabled else PALETTE["text_disabled"])
                pen = QPen(check_color, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
                painter.drawLine(QPointF(x + w * 0.24, y + h * 0.52), QPointF(x + w * 0.43, y + h * 0.72))
                painter.drawLine(QPointF(x + w * 0.43, y + h * 0.72), QPointF(x + w * 0.77, y + h * 0.30))
            painter.restore()
            return

        if element in (
            QStyle.PrimitiveElement.PE_IndicatorArrowDown,
            QStyle.PrimitiveElement.PE_IndicatorArrowUp,
        ):
            enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
            color = QColor(PALETTE["text_secondary"] if enabled else PALETTE["text_disabled"])
            cx = option.rect.center().x()
            cy = option.rect.center().y()
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            if element == QStyle.PrimitiveElement.PE_IndicatorArrowDown:
                poly = QPolygonF([QPointF(cx - 4, cy - 2), QPointF(cx + 4, cy - 2), QPointF(cx, cy + 3)])
            else:
                poly = QPolygonF([QPointF(cx - 4, cy + 2), QPointF(cx + 4, cy + 2), QPointF(cx, cy - 3)])
            painter.drawPolygon(poly)
            painter.restore()
            return

        super().drawPrimitive(element, option, painter, widget)


class _DarkTitleBarFilter(QObject):
    """Applies the Windows dark title bar attribute when top-level windows are shown."""

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Show and isinstance(watched, QWidget) and watched.isWindow():
            apply_dark_titlebar(watched)
        return False


def apply_dark_titlebar(widget: QWidget) -> bool:
    """Enable Windows immersive dark title bar on a top-level widget; safe no-op elsewhere."""
    if os.name != "nt":
        return False
    try:
        if QGuiApplication.platformName().lower() in {"offscreen", "minimal"}:
            return False
        hwnd = int(widget.winId())
        if not hwnd:
            return False
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        enabled = ctypes.c_int(1)
        size = ctypes.sizeof(enabled)
        res = dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(DWMWA_USE_IMMERSIVE_DARK_MODE),
            ctypes.byref(enabled),
            ctypes.c_uint(size),
        )
        if res != 0:
            res = dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(_DWMWA_USE_IMMERSIVE_DARK_MODE_FALLBACK),
                ctypes.byref(enabled),
                ctypes.c_uint(size),
            )
        return res == 0
    except Exception:
        return False


def build_palette() -> QPalette:
    """Construct the Copper Cue QPalette."""
    p = QPalette()
    base = QColor(PALETTE["base"])
    canvas = QColor(PALETTE["canvas"])
    surface = QColor(PALETTE["surface"])
    alt_row = QColor(PALETTE["alt_row"])
    text_primary = QColor(PALETTE["text_primary"])
    text_secondary = QColor(PALETTE["text_secondary"])
    text_disabled = QColor(PALETTE["text_disabled"])
    accent = QColor(PALETTE["accent"])
    accent_hover = QColor(PALETTE["accent_hover"])
    accent_muted = QColor(PALETTE["accent_muted"])
    on_accent = QColor(PALETTE["on_accent"])

    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
        p.setColor(group, QPalette.ColorRole.Window, base)
        p.setColor(group, QPalette.ColorRole.WindowText, text_primary)
        p.setColor(group, QPalette.ColorRole.Base, canvas)
        p.setColor(group, QPalette.ColorRole.AlternateBase, alt_row)
        p.setColor(group, QPalette.ColorRole.ToolTipBase, surface)
        p.setColor(group, QPalette.ColorRole.ToolTipText, text_primary)
        p.setColor(group, QPalette.ColorRole.Text, text_primary)
        p.setColor(group, QPalette.ColorRole.Button, surface)
        p.setColor(group, QPalette.ColorRole.ButtonText, text_primary)
        p.setColor(group, QPalette.ColorRole.BrightText, text_primary)
        p.setColor(group, QPalette.ColorRole.Highlight, accent)
        p.setColor(group, QPalette.ColorRole.HighlightedText, on_accent)
        p.setColor(group, QPalette.ColorRole.Link, accent_hover)
        p.setColor(group, QPalette.ColorRole.LinkVisited, accent_muted)
        p.setColor(group, QPalette.ColorRole.PlaceholderText, text_secondary)

    p.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Window, base)
    p.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, text_disabled)
    p.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Base, base)
    p.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, text_disabled)
    p.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Button, alt_row)
    p.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, text_disabled)
    p.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Highlight, QColor(PALETTE["surface_raised"]))
    p.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.HighlightedText, text_disabled)
    return p


def build_stylesheet() -> str:
    """Return the full Copper Cue PySide6 QSS stylesheet."""
    c = PALETTE
    return f"""
/* Base window & typography */
QWidget {{
    background-color: {c["base"]};
    color: {c["text_primary"]};
    font-family: "Segoe UI Variable", "Segoe UI", sans-serif;
    font-size: 13px;
}}

QDialog, QMessageBox {{
    background-color: {c["base"]};
}}

QLabel {{
    background-color: transparent;
    color: {c["text_primary"]};
}}

QLabel[role="title"] {{
    font-size: 16px;
    font-weight: 600;
    color: {c["text_primary"]};
}}

QLabel[role="section"] {{
    font-size: 15px;
    font-weight: 600;
    color: {c["text_primary"]};
}}

QLabel[role="eyebrow"] {{
    font-size: 11px;
    font-weight: 600;
    color: {c["text_secondary"]};
    letter-spacing: 1.5px;
}}

QLabel[role="muted"] {{
    font-size: 12px;
    color: {c["text_secondary"]};
}}

QLabel[role="mono"], QLineEdit[role="mono"] {{
    font-family: "Cascadia Mono", "Consolas", monospace;
    font-size: 12px;
    color: {c["text_mono"]};
}}

QLabel[role="error"] {{
    color: {c["danger"]};
    font-weight: 500;
}}

QLabel[role="warning"] {{
    color: {c["warning"]};
    font-weight: 500;
}}

QLabel[role="success"] {{
    color: {c["success"]};
    font-weight: 500;
}}

QLabel[role="live"] {{
    color: {c["live"]};
    font-weight: 600;
}}

/* Cards & group boxes */
QFrame[role="card"], QWidget[role="card"] {{
    background-color: {c["surface"]};
    border: 1px solid {c["border"]};
    border-radius: 8px;
}}

QGroupBox {{
    background-color: {c["surface"]};
    border: 1px solid {c["border"]};
    border-radius: 8px;
    margin-top: 14px;
    padding: 16px 14px 14px 14px;
    font-weight: 600;
}}

QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 12px;
    padding: 0 6px;
    background-color: {c["base"]};
    color: {c["text_secondary"]};
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 1.2px;
}}

QGroupBox:disabled {{
    color: {c["text_disabled"]};
    border-color: {c["surface_raised"]};
}}

/* Buttons */
QPushButton {{
    background-color: {c["surface"]};
    color: {c["text_primary"]};
    border: 1px solid {c["border"]};
    border-radius: 6px;
    padding: 6px 14px;
    min-height: 20px;
    font-weight: 500;
}}

QPushButton:hover {{
    background-color: {c["surface_raised"]};
    border-color: {c["border_strong"]};
}}

QPushButton:pressed {{
    background-color: {c["base"]};
    border-color: {c["border"]};
}}

QPushButton:focus {{
    border-color: {c["accent"]};
}}

QPushButton:disabled {{
    background-color: {c["alt_row"]};
    color: {c["text_disabled"]};
    border-color: {c["surface_raised"]};
}}

QPushButton[variant="primary"] {{
    background-color: {c["accent"]};
    color: {c["on_accent"]};
    border: 1px solid {c["accent"]};
    font-weight: 600;
}}

QPushButton[variant="primary"]:hover {{
    background-color: {c["accent_hover"]};
    border-color: {c["accent_hover"]};
}}

QPushButton[variant="primary"]:pressed {{
    background-color: {c["accent_pressed"]};
    border-color: {c["accent_pressed"]};
}}

QPushButton[variant="primary"]:disabled {{
    background-color: {c["surface_raised"]};
    color: {c["text_disabled"]};
    border-color: {c["border"]};
}}

QPushButton[variant="danger"] {{
    background-color: {c["surface"]};
    color: {c["danger"]};
    border: 1px solid {c["danger"]};
    font-weight: 500;
}}

QPushButton[variant="danger"]:hover {{
    background-color: rgba(212, 101, 90, 0.16);
    border-color: {c["danger"]};
}}

QPushButton[variant="danger"]:pressed {{
    background-color: {c["danger"]};
    color: {c["on_accent"]};
}}

QPushButton[variant="danger"]:disabled {{
    background-color: {c["alt_row"]};
    color: {c["text_disabled"]};
    border-color: {c["surface_raised"]};
}}

/* Inputs */
QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QComboBox {{
    background-color: {c["canvas"]};
    color: {c["text_primary"]};
    border: 1px solid {c["border"]};
    border-radius: 6px;
    padding: 6px 10px;
    min-height: 20px;
    selection-background-color: {c["accent"]};
    selection-color: {c["on_accent"]};
}}

QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QComboBox:focus {{
    border: 1px solid {c["accent"]};
}}

QLineEdit:read-only {{
    background-color: {c["base"]};
    color: {c["text_mono"]};
}}

QLineEdit:disabled, QTextEdit:disabled, QPlainTextEdit:disabled, QSpinBox:disabled, QComboBox:disabled {{
    background-color: {c["base"]};
    color: {c["text_disabled"]};
    border-color: {c["surface_raised"]};
}}

QComboBox {{
    padding-right: 26px;
}}

QComboBox QAbstractItemView {{
    background-color: {c["surface"]};
    color: {c["text_primary"]};
    border: 1px solid {c["border_strong"]};
    border-radius: 6px;
    padding: 4px;
    selection-background-color: {c["selection_tint"]};
    selection-color: {c["text_primary"]};
    outline: none;
}}

QSpinBox::up-button, QSpinBox::down-button {{
    width: 20px;
    border: none;
    background-color: transparent;
}}

QSpinBox::up-button:hover, QSpinBox::down-button:hover {{
    background-color: {c["surface_raised"]};
}}

/* Underline Tabs */
QTabWidget::pane {{
    border: 1px solid {c["border"]};
    border-radius: 8px;
    background-color: {c["base"]};
    padding: 4px;
    top: -1px;
}}

QTabBar {{
    background-color: transparent;
}}

QTabBar::tab {{
    background-color: transparent;
    color: {c["text_secondary"]};
    border: none;
    border-bottom: 2px solid transparent;
    padding: 8px 12px;
    margin-right: 2px;
    font-weight: 500;
}}

QTabBar::tab:hover {{
    color: {c["text_primary"]};
}}

QTabBar::tab:selected {{
    color: {c["text_primary"]};
    border-bottom: 2px solid {c["accent"]};
    font-weight: 600;
}}

/* Tables & Lists */
QTableWidget, QTableView, QListWidget {{
    background-color: {c["base"]};
    alternate-background-color: {c["alt_row"]};
    color: {c["text_primary"]};
    border: 1px solid {c["border"]};
    border-radius: 8px;
    gridline-color: {c["row_hover"]};
    selection-background-color: {c["selection_tint"]};
    selection-color: {c["text_primary"]};
    outline: none;
}}

QTableWidget::item, QTableView::item, QListWidget::item {{
    padding: 7px 10px;
    border: none;
}}

QTableWidget::item:hover, QTableView::item:hover, QListWidget::item:hover {{
    background-color: {c["row_hover"]};
}}

QTableWidget::item:selected, QTableView::item:selected, QListWidget::item:selected {{
    background-color: {c["selection_tint"]};
    color: {c["text_primary"]};
}}

QHeaderView {{
    background-color: {c["surface"]};
    border: none;
}}

QHeaderView::section {{
    background-color: {c["surface"]};
    color: {c["text_secondary"]};
    border: none;
    border-bottom: 1px solid {c["border"]};
    border-right: 1px solid {c["surface_raised"]};
    padding: 8px 10px;
    font-size: 11px;
    font-weight: 600;
}}

QHeaderView::section:last {{
    border-right: none;
}}

QTableCornerButton::section {{
    background-color: {c["surface"]};
    border: none;
    border-bottom: 1px solid {c["border"]};
}}

/* Thin Cue Progress Bar */
QProgressBar {{
    background-color: {c["surface_raised"]};
    border: none;
    border-radius: 3px;
    min-height: 6px;
    max-height: 6px;
    text-align: center;
    color: transparent;
}}

QProgressBar::chunk {{
    border-radius: 3px;
    background: qlineargradient(
        x1: 0, y1: 0, x2: 1, y2: 0,
        stop: 0 {c["accent_pressed"]},
        stop: 0.55 {c["accent"]},
        stop: 1 {c["accent_hover"]}
    );
}}

/* Checkboxes */
QCheckBox {{
    spacing: 8px;
    background-color: transparent;
    color: {c["text_primary"]};
}}

QCheckBox:disabled {{
    color: {c["text_disabled"]};
}}

QCheckBox::indicator {{
    width: 16px;
    height: 16px;
}}

/* Scroll Areas & Slim Scrollbars */
QScrollArea {{
    border: 1px solid {c["border"]};
    border-radius: 8px;
    background-color: {c["base"]};
}}

QScrollBar:vertical {{
    background-color: {c["base"]};
    width: 8px;
    margin: 2px 0;
    border: none;
}}

QScrollBar::handle:vertical {{
    background-color: {c["border"]};
    border-radius: 4px;
    min-height: 28px;
}}

QScrollBar::handle:vertical:hover {{
    background-color: {c["border_strong"]};
}}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    height: 0px;
    background: none;
    border: none;
}}

QScrollBar:horizontal {{
    background-color: {c["base"]};
    height: 8px;
    margin: 0 2px;
    border: none;
}}

QScrollBar::handle:horizontal {{
    background-color: {c["border"]};
    border-radius: 4px;
    min-width: 28px;
}}

QScrollBar::handle:horizontal:hover {{
    background-color: {c["border_strong"]};
}}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    width: 0px;
    background: none;
    border: none;
}}

/* Menus & Tooltips */
QMenu {{
    background-color: {c["surface"]};
    color: {c["text_primary"]};
    border: 1px solid {c["border"]};
    border-radius: 6px;
    padding: 4px;
}}

QMenu::item {{
    padding: 6px 20px 6px 12px;
    border-radius: 4px;
}}

QMenu::item:selected {{
    background-color: {c["selection_tint"]};
    color: {c["text_primary"]};
}}

QMenu::item:disabled {{
    color: {c["text_disabled"]};
}}

QMenu::separator {{
    height: 1px;
    background-color: {c["border"]};
    margin: 4px 6px;
}}

QToolTip {{
    background-color: {c["surface"]};
    color: {c["text_primary"]};
    border: 1px solid {c["border_strong"]};
    border-radius: 6px;
    padding: 6px 8px;
}}
"""


def set_button_variant(button: QPushButton, variant: str) -> None:
    """Apply a Copper Cue button variant ('primary', 'danger', or '') and repolish."""
    button.setProperty("variant", variant)
    style = button.style()
    if style is not None:
        style.unpolish(button)
        style.polish(button)


def set_widget_role(widget: QWidget, role: str) -> None:
    """Apply a Copper Cue typography/surface role property and repolish."""
    widget.setProperty("role", role)
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)


def status_color(record: Recording) -> QColor:
    """Return the semantic Copper Cue foreground color for a recording's Status cell."""
    if record.vmix_state == "recording" or record.status == Status.UPLOADING:
        return QColor(PALETTE["live"])
    if record.status == Status.UPLOADED:
        return QColor(PALETTE["success"])
    if record.status == Status.FAILED or not record.available:
        return QColor(PALETTE["danger"])
    if record.vmix_state == "interrupted" or record.status in {
        Status.APPROVED,
        Status.WAITING,
        Status.DETECTING,
    }:
        return QColor(PALETTE["warning"])
    if record.status == Status.READY:
        return QColor(PALETTE["accent_hover"])
    if record.status == Status.SKIPPED:
        return QColor(PALETTE["text_secondary"])
    return QColor(PALETTE["text_primary"])


def transcript_color(record: Recording) -> QColor:
    """Return the semantic Copper Cue foreground color for a recording's Transcript cell."""
    if record.transcription_status == "transcribing" or record.drive_status == "uploading":
        return QColor(PALETTE["live"])
    if record.transcription_status == "failed":
        return QColor(PALETTE["danger"])
    if record.transcription_status == "completed":
        if record.drive_status == "failed":
            return QColor(PALETTE["warning"])
        return QColor(PALETTE["success"])
    if record.transcription_status == "pending":
        return QColor(PALETTE["info"])
    return QColor(PALETTE["text_secondary"])


def apply_theme(app: QApplication) -> None:
    """Apply the Copper Cue style, QPalette, QSS stylesheet, and dark title bar hook."""
    style = CopperCueStyle()
    app.setStyle(style)
    app._copper_cue_style = style  # type: ignore[attr-defined]
    app.setPalette(build_palette())
    app.setStyleSheet(build_stylesheet())
    if not getattr(app, "_copper_cue_titlebar_filter", None):
        titlebar_filter = _DarkTitleBarFilter(app)
        app.installEventFilter(titlebar_filter)
        app._copper_cue_titlebar_filter = titlebar_filter  # type: ignore[attr-defined]
