"""界面主题：与飞牛小管家「影视」页共用同一套 Apple HIG 语义色。

theme.qss 是模板，里面的 {{token}} 占位符会在启动时按系统浅色 / 深色外观替换。
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPalette, QPen
from PySide6.QtWidgets import QCheckBox, QSizePolicy

LIGHT = {
    "bg": "#F2F2F7",
    "cell": "#FFFFFF",
    "label": "#1D1D1F",
    "label2": "#6E6E73",
    "label3": "#8E8E93",
    "sep": "#E5E5EA",
    "sepStrong": "#D5D5DA",
    "fill": "#F2F2F7",
    "fill2": "#EAEAEF",
    "track": "#E9E9EE",
    "placeholder": "#75757A",
    "accent": "#007AFF",
    "accentFill": "#0071EC",
    "accentHover": "#0064D2",
    "accentPressed": "#0059BD",
    "accentDisabled": "#A9CDF9",
    "accentText": "#0062CE",
    "accentTint": "#E7F2FF",
    "success": "#146C2E",
    "successTint": "#E8F5EC",
    "warn": "#8A3D00",
    "warnTint": "#FFF1DF",
    "danger": "#C90014",
    "dangerFill": "#D70015",
    "dangerTint": "#FDEBEA",
    "green": "#34C759",
    "switchOff": "#E9E9EB",
    "switchBorder": "#D1D1D6",
    "logBg": "#F7F7FA",
    "hover": "#F0F0F4",
    "selected": "#E7F2FF",
    "disabledText": "#A1A1A6",
    "disabledFill": "#F2F2F7",
    "brand": "#0071EC",
}

DARK = {
    "bg": "#000000",
    "cell": "#1C1C1E",
    "label": "#FFFFFF",
    "label2": "#A1A1A6",
    "label3": "#8E8E93",
    "sep": "#38383A",
    "sepStrong": "#48484A",
    "fill": "#1C1C1E",
    "fill2": "#2C2C2E",
    "track": "#2C2C2E",
    "placeholder": "#8E8E93",
    "accent": "#0A84FF",
    "accentFill": "#0974DF",
    "accentHover": "#1A8FFF",
    "accentPressed": "#0A84FF",
    "accentDisabled": "#234B6E",
    "accentText": "#3F9EFF",
    "accentTint": "#0E2E50",
    "success": "#4CD964",
    "successTint": "#12351D",
    "warn": "#FFB340",
    "warnTint": "#3B2A12",
    "danger": "#FF6961",
    "dangerFill": "#C90014",
    "dangerTint": "#3A1616",
    "green": "#30D158",
    "switchOff": "#39393D",
    "switchBorder": "#48484A",
    "logBg": "#141416",
    "hover": "#2A2A2D",
    "selected": "#0E2E50",
    "disabledText": "#636366",
    "disabledFill": "#242426",
    "brand": "#0974DF",
}

_current: dict[str, str] = dict(LIGHT)
_dark = False


def _system_is_dark() -> bool:
    try:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QGuiApplication

        hints = QGuiApplication.styleHints()
        if hasattr(hints, "colorScheme"):
            return hints.colorScheme() == Qt.ColorScheme.Dark
    except Exception:  # noqa: BLE001 - 取不到系统外观时按浅色处理
        pass
    return False


def token(name: str) -> str:
    return _current.get(name, LIGHT.get(name, "#000000"))


def is_dark() -> bool:
    return _dark


def repolish(widget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


def set_property(widget, name: str, value) -> None:
    if widget.property(name) == value:
        return
    widget.setProperty(name, value)
    repolish(widget)


def _build_palette(tokens: dict[str, str]) -> QPalette:
    pal = QPalette()
    pal.setColor(QPalette.Window, QColor(tokens["bg"]))
    pal.setColor(QPalette.WindowText, QColor(tokens["label"]))
    pal.setColor(QPalette.Base, QColor(tokens["cell"]))
    pal.setColor(QPalette.AlternateBase, QColor(tokens["logBg"]))
    pal.setColor(QPalette.Text, QColor(tokens["label"]))
    pal.setColor(QPalette.Button, QColor(tokens["cell"]))
    pal.setColor(QPalette.ButtonText, QColor(tokens["label"]))
    pal.setColor(QPalette.Highlight, QColor(tokens["accent"]))
    pal.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))
    pal.setColor(QPalette.ToolTipBase, QColor(tokens["cell"]))
    pal.setColor(QPalette.ToolTipText, QColor(tokens["label"]))
    pal.setColor(QPalette.PlaceholderText, QColor(tokens["placeholder"]))
    pal.setColor(QPalette.Disabled, QPalette.Text, QColor(tokens["disabledText"]))
    pal.setColor(QPalette.Disabled, QPalette.ButtonText, QColor(tokens["disabledText"]))
    return pal


def _chevron_icon(color: str) -> str:
    """在临时目录画一个 macOS 风格的向下箭头，供 QSS 的下拉框使用。"""
    image = QImage(32, 32, QImage.Format_ARGB32)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing, True)
    pen = QPen(QColor(color), 3.4)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    painter.setPen(pen)
    painter.drawPolyline(
        [QPointF(8.5, 12.0), QPointF(16.0, 19.5), QPointF(23.5, 12.0)]
    )
    painter.end()
    target = Path(tempfile.gettempdir()) / f"mediashelf-chevron-{color.strip('#')}.png"
    image.save(str(target), "PNG")
    return target.as_posix()


def apply_theme(app, force_dark: bool | None = None) -> None:
    """按系统浅色 / 深色外观载入 theme.qss 模板。"""
    global _current, _dark
    _dark = _system_is_dark() if force_dark is None else force_dark
    _current = dict(DARK if _dark else LIGHT)
    qss_path = Path(__file__).resolve().parent / "theme.qss"
    try:
        template = qss_path.read_text(encoding="utf-8")
    except OSError:
        template = ""
    css = template
    for key, value in sorted(_current.items(), key=lambda item: len(item[0]), reverse=True):
        css = css.replace("{{" + key + "}}", value)
    css = css.replace("{{chevron}}", _chevron_icon(_current["label2"]))
    app.setPalette(_build_palette(_current))
    app.setStyleSheet(css)


class AppleSwitch(QCheckBox):
    """macOS 风格开关；保留 QCheckBox 的 isChecked / toggled 等 API。"""

    TRACK_W = 40
    TRACK_H = 24
    GAP = 8

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.setMinimumHeight(30)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        text_w = self.fontMetrics().horizontalAdvance(self.text()) if self.text() else 0
        extra = (self.GAP + text_w + 4) if text_w else 0
        return QSize(self.TRACK_W + extra, 30)

    def hitButton(self, pos) -> bool:  # noqa: N802 - Qt API
        return self.rect().contains(pos)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = self.rect()
        top = (rect.height() - self.TRACK_H) / 2
        track = QRectF(0.5, top + 0.5, self.TRACK_W - 1, self.TRACK_H - 1)
        checked = self.isChecked()
        enabled = self.isEnabled()

        if self.hasFocus():
            painter.setPen(QPen(QColor(token("accent")), 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(
                track.adjusted(-2, -2, 2, 2), self.TRACK_H / 2 + 2, self.TRACK_H / 2 + 2
            )

        painter.setPen(QPen(QColor(token("green" if checked else "switchBorder")), 1))
        painter.setBrush(QColor(token("green" if checked else "switchOff")))
        painter.drawRoundedRect(track, self.TRACK_H / 2, self.TRACK_H / 2)

        knob = 20.0
        x = self.TRACK_W - knob - 2 if checked else 2
        knob_rect = QRectF(x, top + 2, knob, knob)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 36))
        painter.drawEllipse(knob_rect.translated(0, 1))
        painter.setBrush(QColor("#FFFFFF"))
        painter.drawEllipse(knob_rect)

        if not enabled:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(255, 255, 255, 120))
            painter.drawRoundedRect(track, self.TRACK_H / 2, self.TRACK_H / 2)

        if self.text():
            painter.setPen(QColor(token("label" if enabled else "disabledText")))
            painter.setFont(self.font())
            painter.drawText(
                rect.adjusted(self.TRACK_W + self.GAP, 0, 0, 0),
                Qt.AlignVCenter | Qt.AlignLeft,
                self.text(),
            )