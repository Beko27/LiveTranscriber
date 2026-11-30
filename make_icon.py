"""Draws the app icon (icon.png for the tray, icon.ico for the .exe)."""
import sys
from pathlib import Path

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QLinearGradient, QPainter

HERE = Path(__file__).resolve().parent


def draw(size=256):
    img = QImage(size, size, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)

    grad = QLinearGradient(0, 0, size, size)
    grad.setColorAt(0, QColor("#6d5dfc"))
    grad.setColorAt(1, QColor("#1fa2ff"))
    p.setBrush(grad)
    m = size * 0.06
    p.drawRoundedRect(QRectF(m, m, size - 2 * m, size - 2 * m), size * 0.24, size * 0.24)

    # three caption lines; the last one is the "live" one
    h = size * 0.095
    x = size * 0.24
    for i, (w, alpha) in enumerate([(0.52, 255), (0.40, 255), (0.27, 150)]):
        p.setBrush(QColor(255, 255, 255, alpha))
        y = size * (0.315 + i * 0.145)
        p.drawRoundedRect(QRectF(x, y, size * w, h), h / 2, h / 2)
    p.end()
    return img


if __name__ == "__main__":
    app = QGuiApplication(sys.argv)
    image = draw()
    image.save(str(HERE / "icon.png"))
    ok = image.save(str(HERE / "icon.ico"))
    print("icon.png written, icon.ico", "written" if ok else "FAILED")
