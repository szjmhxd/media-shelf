"""由 assets/icon.svg 生成应用图标（多尺寸 ico / 1024 png）与界面品牌标记。"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

MASTER = 1024
INSET = 24
RADIUS = 224
ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
SVG = ASSETS / "icon.svg"
UI_LOGO = ROOT / "mediashelf" / "ui" / "assets" / "logo.png"


def _painter(image: QImage) -> QPainter:
    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    return painter


def _renderer() -> QSvgRenderer:
    renderer = QSvgRenderer(str(SVG))
    if not renderer.isValid():
        raise RuntimeError(f"无法解析 SVG: {SVG}")
    return renderer


def render_mark(size: int) -> QImage:
    """透明底蓝色标记，用于界面品牌位与空状态。"""
    image = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    painter = _painter(image)
    _renderer().render(painter, QRectF(0, 0, size, size))
    painter.end()
    return image


def render_app_icon() -> QImage:
    """白色圆角底板 + 蓝色标记，供 Windows 任务栏与可执行文件使用。"""
    image = QImage(MASTER, MASTER, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    painter = _painter(image)
    tile = QRectF(INSET, INSET, MASTER - INSET * 2, MASTER - INSET * 2)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor("#ffffff"))
    painter.drawRoundedRect(tile, RADIUS, RADIUS)
    _renderer().render(painter, tile)
    painter.end()
    return image


def main() -> int:
    app = QGuiApplication.instance() or QGuiApplication([])
    ASSETS.mkdir(parents=True, exist_ok=True)
    UI_LOGO.parent.mkdir(parents=True, exist_ok=True)

    master = render_app_icon()
    icon_png = ASSETS / "icon.png"
    if not master.save(str(icon_png)):
        raise RuntimeError(f"无法写入 {icon_png}")

    sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]
    with Image.open(icon_png) as img:
        img.save(ASSETS / "icon.ico", sizes=sizes)

    logo = render_mark(256)
    if not logo.save(str(UI_LOGO)):
        raise RuntimeError(f"无法写入 {UI_LOGO}")

    print("已写入", ASSETS / "icon.ico", (ASSETS / "icon.ico").stat().st_size, "bytes")
    print("已写入", icon_png, icon_png.stat().st_size, "bytes")
    print("已写入", UI_LOGO, UI_LOGO.stat().st_size, "bytes")
    del app
    return 0


if __name__ == "__main__":
    raise SystemExit(main())