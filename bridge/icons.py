"""Programmatically drawn crisp status icons for window and system tray."""

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap, QRadialGradient
from PySide6.QtWidgets import QWidget

# Connection states:
#   "disconnected" -> Gray
#   "connecting"   -> Amber
#   "usb"          -> Green
#   "ble"          -> Blue
STATE_COLORS = {
    "disconnected": QColor("#7B8494"),
    "connecting":   QColor("#F59E0B"),
    "usb":          QColor("#22C55E"),
    "ble":          QColor("#3B82F6"),
}


def make_status_icon(state: str = "disconnected", size: int = 64) -> QIcon:
    color = STATE_COLORS.get(state, STATE_COLORS["disconnected"])

    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)

    # Outer dark ring for high visibility on both light & dark taskbars
    pad = size * 0.06
    outer = QRectF(pad, pad, size - 2 * pad, size - 2 * pad)
    painter.setBrush(QColor("#111827"))
    painter.setPen(QPen(color, size * 0.09))
    painter.drawEllipse(outer)

    # Minimal crosshair / head-tracker reticle inside
    cx, cy = size / 2.0, size / 2.0
    r = size * 0.22
    reticle_pen = QPen(QColor("#F9FAFB"), size * 0.055, Qt.SolidLine, Qt.RoundCap)
    painter.setPen(reticle_pen)
    painter.drawLine(cx - r, cy, cx + r, cy)
    painter.drawLine(cx, cy - r, cx, cy + r)

    # Inner status dot at bottom-right
    dot_r = size * 0.16
    dot_x = size - dot_r * 2.1
    dot_y = size - dot_r * 2.1
    painter.setBrush(color)
    painter.setPen(QPen(QColor("#111827"), size * 0.04))
    painter.drawEllipse(QRectF(dot_x, dot_y, dot_r * 1.9, dot_r * 1.9))

    painter.end()
    return QIcon(pixmap)


class LedIndicator(QWidget):
    """Aviation-style 3-state LED indicator: 'gray' (not running), 'red' (disconnected), 'green' (streaming)."""

    LED_PALETTE = {
        "gray":  (QColor("#9CA3AF"), QColor("#6B7280"), QColor("#374151")),
        "red":   (QColor("#FCA5A5"), QColor("#EF4444"), QColor("#7F1D1D")),
        "green": (QColor("#86EFAC"), QColor("#22C55E"), QColor("#14532D")),
    }

    def __init__(self, diameter: int = 14, parent=None):
        super().__init__(parent)
        self._state = "gray"
        self.setFixedSize(diameter + 4, diameter + 4)

    def set_state(self, state: str):
        if state != self._state:
            self._state = state if state in self.LED_PALETTE else "gray"
            self.update()

    def paintEvent(self, _event):
        hi, mid, dark = self.LED_PALETTE.get(self._state, self.LED_PALETTE["gray"])
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        cx = self.width() * 0.5
        cy = self.height() * 0.5
        r = min(self.width(), self.height()) * 0.42

        # Soft outer glow for active red/green states
        if self._state in ("red", "green"):
            glow = QRadialGradient(QPointF(cx, cy), r * 1.35)
            glow_col = QColor(mid)
            glow_col.setAlpha(110)
            glow.setColorAt(0.4, glow_col)
            glow.setColorAt(1.0, QColor(mid.red(), mid.green(), mid.blue(), 0))
            painter.setPen(Qt.NoPen)
            painter.setBrush(glow)
            painter.drawEllipse(QPointF(cx, cy), r * 1.35, r * 1.35)

        # Glossy LED bulb gradient
        grad = QRadialGradient(QPointF(cx - r * 0.32, cy - r * 0.32), r * 1.3)
        grad.setColorAt(0.0, hi)
        grad.setColorAt(0.55, mid)
        grad.setColorAt(1.0, dark)

        painter.setPen(QPen(QColor("#1F2937"), 1.0))
        painter.setBrush(grad)
        painter.drawEllipse(QPointF(cx, cy), r, r)
        painter.end()
