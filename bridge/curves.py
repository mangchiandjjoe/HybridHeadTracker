"""FaceTrackNoIR-style 6DoF asymmetric response curves with joined Left/Right and Up/Down editors."""

import copy
import sys
import threading
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QMouseEvent, QPainter, QPainterPath, QPen, QPixmap

from i18n import tr
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from icons import LedIndicator


def default_curves_dict() -> Dict[str, dict]:
    # Center-precision J-curves (TrackIR Flight/Precision style):
    #   - Flat micro-deadzone + gentle slope near center (rock-solid HUD/instrument view)
    #   - Strong acceleration further out (effortless check-six & canopy scan)
    return {
        "yaw": {
            "max_in": 50.0,
            "max_out": 180.0,
            "invert": False,
            "enabled": True,
            "neg_points": [[0.0, 0.0], [2.0, 0.0], [10.0, 10.0], [20.0, 55.0], [32.0, 130.0], [42.0, 180.0]],
            "pos_points": [[0.0, 0.0], [2.0, 0.0], [10.0, 10.0], [20.0, 55.0], [32.0, 130.0], [42.0, 180.0]],
        },
        "pitch": {
            "max_in": 45.0,
            "max_out": 120.0,
            "neg_max_out": 90.0,   # Pitch Down limited to 90 deg by default
            "pos_max_out": 120.0,  # Pitch Up limited to 120 deg (leaning back in a chair)
            "invert": False,
            "enabled": True,
            "pos_points": [[0.0, 0.0], [2.0, 0.0], [9.0, 10.0], [18.0, 48.0], [28.0, 92.0], [35.0, 120.0]],
            "neg_points": [[0.0, 0.0], [2.0, 0.0], [10.0, 10.0], [22.0, 48.0], [36.0, 90.0]],
        },
        "roll": {
            "max_in": 45.0,
            "max_out": 90.0,
            "invert": False,
            "enabled": True,
            "neg_points": [[0.0, 0.0], [2.0, 0.0], [15.0, 8.0], [30.0, 35.0], [45.0, 60.0]],
            "pos_points": [[0.0, 0.0], [2.0, 0.0], [15.0, 8.0], [30.0, 35.0], [45.0, 60.0]],
        },
        "x": {
            "max_in": 25.0,
            "max_out": 50.0,
            "invert": False,
            "enabled": True,
            "neg_points": [[0.0, 0.0], [1.3, 0.0], [8.0, 6.0], [16.0, 24.0], [25.0, 45.0]],
            "pos_points": [[0.0, 0.0], [1.3, 0.0], [8.0, 6.0], [16.0, 24.0], [25.0, 45.0]],
        },
        "y": {
            "max_in": 20.0,
            "max_out": 40.0,
            "invert": False,
            "enabled": True,
            "pos_points": [[0.0, 0.0], [1.3, 0.0], [7.0, 5.0], [14.0, 20.0], [20.0, 36.0]],
            "neg_points": [[0.0, 0.0], [1.3, 0.0], [7.0, 5.0], [14.0, 20.0], [20.0, 36.0]],
        },
        "z": {
            "max_in": 25.0,
            "max_out": 50.0,
            "invert": False,
            "enabled": True,
            "neg_points": [[0.0, 0.0], [1.3, 0.0], [8.0, 6.0], [16.0, 24.0], [25.0, 45.0]],
            "pos_points": [[0.0, 0.0], [1.3, 0.0], [8.0, 6.0], [16.0, 24.0], [25.0, 45.0]],
        },
    }


def _clean_points(pts) -> Optional[List[List[float]]]:
    if not isinstance(pts, list) or len(pts) < 2:
        return None
    cleaned = sorted(
        [[float(p[0]), float(p[1])] for p in pts if isinstance(p, (list, tuple)) and len(p) == 2],
        key=lambda p: p[0],
    )
    return cleaned if len(cleaned) >= 2 else None


def _eval_piecewise(points: List[List[float]], x_abs: float) -> float:
    if not points:
        return x_abs
    if x_abs <= points[0][0]:
        return points[0][1]
    for i in range(len(points) - 1):
        x0, y0 = points[i]
        x1, y1 = points[i + 1]
        if x_abs <= x1:
            dx = x1 - x0
            if dx <= 1e-6:
                return y1
            t = (x_abs - x0) / dx
            return y0 + t * (y1 - y0)
    return points[-1][1]


class CurveMapper:
    """Thread-safe 6DoF asymmetric curve evaluator (independent - and + curves for every axis)."""

    def __init__(self, data: Optional[Dict[str, dict]] = None, invert_rear_lr: bool = True):
        self._lock = threading.Lock()
        self._data = default_curves_dict()
        self._invert_rear_lr = invert_rear_lr
        if data:
            self.load_dict(data)

    def set_invert_rear_lr(self, enabled: bool):
        with self._lock:
            self._invert_rear_lr = bool(enabled)

    def load_dict(self, data: Optional[Dict[str, dict]]):
        defaults = default_curves_dict()
        merged = copy.deepcopy(defaults)
        if isinstance(data, dict):
            # Migrate legacy pitch_up / pitch_down if present
            if "pitch" not in data and ("pitch_up" in data or "pitch_down" in data):
                pu = data.get("pitch_up", {})
                pd = data.get("pitch_down", {})
                if _clean_points(pu.get("points")):
                    merged["pitch"]["pos_points"] = _clean_points(pu.get("points"))
                if _clean_points(pd.get("points")):
                    merged["pitch"]["neg_points"] = _clean_points(pd.get("points"))

            for key in defaults:
                if key in data and isinstance(data[key], dict):
                    entry = data[key]
                    pos_pts = _clean_points(entry.get("pos_points"))
                    neg_pts = _clean_points(entry.get("neg_points"))
                    legacy_pts = _clean_points(entry.get("points"))
                    if pos_pts:
                        merged[key]["pos_points"] = pos_pts
                    elif legacy_pts:
                        merged[key]["pos_points"] = copy.deepcopy(legacy_pts)
                    if neg_pts:
                        merged[key]["neg_points"] = neg_pts
                    elif legacy_pts:
                        merged[key]["neg_points"] = copy.deepcopy(legacy_pts)

                    for field in ("invert", "enabled"):
                        if field in entry:
                            merged[key][field] = bool(entry[field])
                    for field in ("max_in", "max_out", "pos_max_out", "neg_max_out"):
                        if field in entry:
                            merged[key][field] = float(entry[field])
        with self._lock:
            self._data = merged

    def to_dict(self) -> Dict[str, dict]:
        with self._lock:
            return copy.deepcopy(self._data)

    def get_axis(self, key: str) -> dict:
        with self._lock:
            return copy.deepcopy(self._data[key])

    def set_axis(self, key: str, cfg: dict):
        with self._lock:
            self._data[key] = copy.deepcopy(cfg)

    def reset_all(self):
        with self._lock:
            self._data = default_curves_dict()

    def _eval_axis(self, cfg: dict, raw_val: float) -> float:
        if not cfg.get("enabled", True):
            return 0.0
        if raw_val >= 0.0:
            mag = _eval_piecewise(cfg["pos_points"], raw_val)
            out = mag
        else:
            mag = _eval_piecewise(cfg["neg_points"], -raw_val)
            out = -mag
        if cfg.get("invert", False):
            out = -out
        return out

    def map_pose(
        self,
        x: float,
        y: float,
        z: float,
        yaw: float,
        pitch: float,
        roll: float,
    ) -> Tuple[float, float, float, float, float, float]:
        with self._lock:
            d = self._data
            inv_rear = self._invert_rear_lr
            mx = self._eval_axis(d["x"], x)
            my = self._eval_axis(d["y"], y)
            mz = self._eval_axis(d["z"], z)
            myaw = self._eval_axis(d["yaw"], yaw)
            mpitch = self._eval_axis(d["pitch"], pitch)
            mroll = self._eval_axis(d["roll"], roll)

        # Smoothly invert left/right (X) when looking behind (|Yaw| > 90 deg)
        # Uses a smooth ramp across 75..105 deg so there is no sudden jump at 90 deg.
        if inv_rear and abs(myaw) > 75.0:
            t = min(1.0, (abs(myaw) - 75.0) / 30.0)
            factor = 1.0 - 2.0 * t
            mx *= factor

        return (mx, my, mz, myaw, mpitch, mroll)


class _HalfCurveCanvas(QWidget):
    """
    One side of a joined dual curve:
      - mirror_x=True  : 0 is on the RIGHT edge (used for Left side of Left|Right pair)
      - mirror_y=True  : 0 is on the TOP edge   (used for Down side of Up/Down pair)
    """

    points_modified = Signal()

    def __init__(
        self,
        points: List[List[float]],
        max_in: float,
        max_out: float,
        unit: str,
        side_label: str,
        mirror_x: bool = False,
        mirror_y: bool = False,
        enabled: bool = True,
        parent=None,
    ):
        super().__init__(parent)
        self._points = copy.deepcopy(points)
        self._max_in = max_in
        self._max_out = max_out
        self._unit = unit
        self._side_label = side_label
        self._mirror_x = mirror_x
        self._mirror_y = mirror_y
        self._enabled = enabled
        self._drag_idx: Optional[int] = None
        self._live_in: Optional[float] = None
        self._live_out: Optional[float] = None

        self.setMinimumSize(130, 125)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)
        self.setToolTip("좌클릭: 점 추가 / 드래그: 커브 조절 / 우클릭: 점 삭제")

    def set_side_label(self, label: str):
        self._side_label = label
        self.update()

    def set_data(self, points: List[List[float]], enabled: bool):
        self._points = copy.deepcopy(points)
        self._enabled = enabled
        self.update()

    def get_points(self) -> List[List[float]]:
        return copy.deepcopy(self._points)

    def set_live_point(self, raw_in: Optional[float], mapped_out: Optional[float]):
        self._live_in = raw_in
        self._live_out = mapped_out
        self.update()

    def _plot_rect(self) -> QRectF:
        # Flush seam on the joined center edge; tick labels on outer edges
        if self._mirror_x:
            # Left half of horizontal pair: outer ticks on left, flush seam on right
            left, right, top, bottom = 34, 1, 8, 22
        elif self._mirror_y:
            # Bottom half of vertical pair: flush seam on top, X ticks on bottom
            left, right, top, bottom = 36, 10, 1, 22
        else:
            # Right half of horizontal pair OR top half of vertical pair
            left = 1 if self._side_label.startswith(("우", "앞")) else 36
            right = 34 if self._side_label.startswith(("우", "앞")) else 10
            top = 8
            bottom = 1 if self._side_label.startswith("상") else 22
        return QRectF(
            left,
            top,
            max(20, self.width() - left - right),
            max(20, self.height() - top - bottom),
        )

    def _val_to_px(self, vx: float, vy: float) -> QPointF:
        r = self._plot_rect()
        fx = vx / max(1.0, self._max_in)
        fy = vy / max(1.0, self._max_out)
        px = (r.right() - fx * r.width()) if self._mirror_x else (r.left() + fx * r.width())
        py = (r.top() + fy * r.height()) if self._mirror_y else (r.bottom() - fy * r.height())
        return QPointF(px, py)

    def _px_to_val(self, pos: QPointF) -> Tuple[float, float]:
        r = self._plot_rect()
        if self._mirror_x:
            fx = (r.right() - pos.x()) / max(1.0, r.width())
        else:
            fx = (pos.x() - r.left()) / max(1.0, r.width())
        if self._mirror_y:
            fy = (pos.y() - r.top()) / max(1.0, r.height())
        else:
            fy = (r.bottom() - pos.y()) / max(1.0, r.height())
        fx = max(0.0, min(1.0, fx))
        fy = max(0.0, min(1.0, fy))
        return (round(fx * self._max_in, 1), round(fy * self._max_out, 1))

    def _hit_test(self, pos: QPointF) -> Optional[int]:
        for i, (vx, vy) in enumerate(self._points):
            pt = self._val_to_px(vx, vy)
            if (pt.x() - pos.x()) ** 2 + (pt.y() - pos.y()) ** 2 <= 100:
                return i
        return None

    def mousePressEvent(self, event: QMouseEvent):
        pos = event.position()
        hit = self._hit_test(pos)

        if event.button() == Qt.RightButton:
            if hit is not None and len(self._points) > 2 and hit > 0:
                self._points.pop(hit)
                self.update()
                self.points_modified.emit()
            return

        if event.button() == Qt.LeftButton:
            if hit is not None:
                self._drag_idx = hit
            elif self._plot_rect().contains(pos):
                vx, vy = self._px_to_val(pos)
                self._points.append([vx, vy])
                self._points.sort(key=lambda p: p[0])
                self._drag_idx = self._points.index([vx, vy])
                self.update()
                self.points_modified.emit()

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._drag_idx is None:
            return
        vx, vy = self._px_to_val(event.position())
        pts = self._points
        idx = self._drag_idx

        if idx == 0:
            vx = 0.0
        else:
            min_x = pts[idx - 1][0] + 0.5
            max_x = (pts[idx + 1][0] - 0.5) if idx + 1 < len(pts) else self._max_in
            vx = max(min_x, min(max_x, vx))

        pts[idx] = [round(vx, 1), round(vy, 1)]
        self.update()
        self.points_modified.emit()

    def mouseReleaseEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton:
            self._drag_idx = None

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        r = self._plot_rect()
        enabled = self._enabled

        # Active plot background
        painter.setBrush(QColor("#0F1D33") if enabled else QColor("#181E29"))
        painter.setPen(QPen(QColor("#334155"), 1.0))
        painter.drawRect(r)

        grid_pen = QPen(QColor(148, 163, 184, 38), 1.0, Qt.DashLine)
        label_pen = QPen(QColor("#94A3B8"))
        font = painter.font()
        font.setPointSize(7)
        painter.setFont(font)

        # Grid lines (3 intervals = 0%, 33%, 66%, 100%)
        steps = 4
        for i in range(steps + 1):
            frac = i / float(steps)
            # X ticks
            gx = (r.right() - frac * r.width()) if self._mirror_x else (r.left() + frac * r.width())
            if 0 < i < steps:
                painter.setPen(grid_pen)
                painter.drawLine(QPointF(gx, r.top()), QPointF(gx, r.bottom()))
            if i in (0, 2, 4) and not self._side_label.startswith("상"):
                painter.setPen(label_pen)
                val_x = int(round(frac * self._max_in))
                sign_prefix = "-" if (self._mirror_x and val_x > 0) else ""
                painter.drawText(
                    QRectF(gx - 18, r.bottom() + 2, 36, 16),
                    Qt.AlignCenter,
                    f"{sign_prefix}{val_x}{self._unit}",
                )

            # Y ticks (drawn on outer edge away from center seam)
            gy = (r.top() + frac * r.height()) if self._mirror_y else (r.bottom() - frac * r.height())
            if 0 < i < steps:
                painter.setPen(grid_pen)
                painter.drawLine(QPointF(r.left(), gy), QPointF(r.right(), gy))
            if i in (0, 2, 4):
                painter.setPen(label_pen)
                val_y = int(round(frac * self._max_out))
                sign_y = "-" if (self._mirror_y and val_y > 0) else ""
                if self._side_label.startswith(("우", "앞")):
                    painter.drawText(
                        QRectF(r.right() + 3, gy - 7, 30, 14),
                        Qt.AlignLeft | Qt.AlignVCenter,
                        f"{sign_y}{val_y}",
                    )
                else:
                    painter.drawText(
                        QRectF(2, gy - 7, 31, 14),
                        Qt.AlignRight | Qt.AlignVCenter,
                        f"{sign_y}{val_y}",
                    )

        # Highlight joined zero axis seam
        seam_pen = QPen(QColor("#64748B"), 1.6)
        painter.setPen(seam_pen)
        if self._mirror_x:
            painter.drawLine(QPointF(r.right(), r.top()), QPointF(r.right(), r.bottom()))
        elif self._mirror_y:
            painter.drawLine(QPointF(r.left(), r.top()), QPointF(r.right(), r.top()))

        # Side label badge inside corner
        painter.setPen(QColor("#CBD5E1"))
        badge_align = (Qt.AlignLeft if self._mirror_x else Qt.AlignRight) | (
            Qt.AlignBottom if self._mirror_y else Qt.AlignTop
        )
        painter.drawText(r.adjusted(6, 4, -6, -4), badge_align, self._side_label)

        # Curve fill + polyline
        pts = self._points
        if len(pts) >= 2:
            path = QPainterPath()
            p0 = self._val_to_px(pts[0][0], pts[0][1])
            path.moveTo(p0)
            for vx, vy in pts[1:]:
                path.lineTo(self._val_to_px(vx, vy))
            end_p = self._val_to_px(self._max_in, pts[-1][1])
            path.lineTo(end_p)

            base_y = r.top() if self._mirror_y else r.bottom()
            fill_path = QPainterPath(path)
            fill_path.lineTo(QPointF(end_p.x(), base_y))
            fill_path.lineTo(QPointF(p0.x(), base_y))
            fill_path.closeSubpath()

            fill_col = QColor(56, 189, 248, 36) if enabled else QColor(100, 116, 139, 20)
            painter.fillPath(fill_path, QBrush(fill_col))

            line_col = QColor("#38BDF8") if enabled else QColor("#64748B")
            painter.setPen(QPen(line_col, 2.0))
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(path)

        # Draggable handles
        for i, (vx, vy) in enumerate(pts):
            pt = self._val_to_px(vx, vy)
            is_drag = i == self._drag_idx
            painter.setBrush(QColor("#FACC15") if is_drag else (QColor("#E0F2FE") if enabled else QColor("#64748B")))
            painter.setPen(QPen(QColor("#0284C7") if enabled else QColor("#475569"), 1.5))
            painter.drawEllipse(pt, 5.2 if is_drag else 4.2, 5.2 if is_drag else 4.2)

        # Live red dot
        if enabled and self._live_in is not None and self._live_out is not None:
            li = min(self._max_in, abs(self._live_in))
            lo = min(self._max_out, abs(self._live_out))
            lpt = self._val_to_px(li, lo)
            painter.setBrush(QColor("#EF4444"))
            painter.setPen(QPen(QColor("#FFFFFF"), 1.3))
            painter.drawEllipse(lpt, 5.0, 5.0)

        painter.end()


class DualAxisCurveCard(QFrame):
    """
    Joined 2-sided curve editor card:
      - orientation="horizontal": [Left (-)] | [Right (+)] side-by-side joined at center 0
      - orientation="vertical"  : [Up (+)] / [Down (-)] stacked top-and-bottom joined at center 0
    """

    changed = Signal(str, dict)

    def __init__(
        self,
        key: str,
        title: str,
        unit: str,
        orientation: str,
        neg_label: str,
        pos_label: str,
        cfg: dict,
        default_cfg: dict,
        parent=None,
    ):
        super().__init__(parent)
        self.key = key
        self.orientation = orientation
        self._cfg = copy.deepcopy(cfg)
        self._default_cfg = copy.deepcopy(default_cfg)

        self.setFrameShape(QFrame.StyledPanel)
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(4)

        # Header controls
        header = QHBoxLayout()
        header.setSpacing(6)
        self._lbl_title = QLabel(title)
        self._lbl_title.setStyleSheet("font-weight: bold;")

        self.chk_enable = QCheckBox(tr("chk_enable"))
        self.chk_enable.setChecked(cfg.get("enabled", True))
        self.chk_enable.stateChanged.connect(self._on_header_changed)

        self.chk_invert = QCheckBox(tr("chk_invert"))
        self.chk_invert.setChecked(cfg.get("invert", False))
        self.chk_invert.stateChanged.connect(self._on_header_changed)

        self.chk_sym = QCheckBox(tr("chk_sym"))
        self.chk_sym.setChecked(False)

        self.btn_reset = QPushButton(tr("btn_reset"))
        self.btn_reset.setMinimumWidth(52)
        self.btn_reset.clicked.connect(self._on_reset)

        header.addWidget(self._lbl_title, 1)
        header.addWidget(self.chk_enable)
        header.addWidget(self.chk_invert)
        header.addWidget(self.chk_sym)
        header.addWidget(self.btn_reset)
        root.addLayout(header)

        max_in = cfg["max_in"]
        pos_max_out = cfg.get("pos_max_out", cfg["max_out"])
        neg_max_out = cfg.get("neg_max_out", cfg["max_out"])
        enabled = cfg.get("enabled", True)

        if orientation == "horizontal":
            # Left (-) | Right (+) side-by-side joined at center
            pair_layout = QHBoxLayout()
            pair_layout.setContentsMargins(0, 0, 0, 0)
            pair_layout.setSpacing(0)

            self.neg_canvas = _HalfCurveCanvas(
                cfg["neg_points"], max_in, neg_max_out, unit, neg_label,
                mirror_x=True, mirror_y=False, enabled=enabled,
            )
            self.pos_canvas = _HalfCurveCanvas(
                cfg["pos_points"], max_in, pos_max_out, unit, pos_label,
                mirror_x=False, mirror_y=False, enabled=enabled,
            )
            pair_layout.addWidget(self.neg_canvas, 1)
            pair_layout.addWidget(self.pos_canvas, 1)
            root.addLayout(pair_layout, 1)
        else:
            # Up (+) / Down (-) stacked top-and-bottom joined at center
            pair_layout = QVBoxLayout()
            pair_layout.setContentsMargins(0, 0, 0, 0)
            pair_layout.setSpacing(0)

            self.pos_canvas = _HalfCurveCanvas(
                cfg["pos_points"], max_in, pos_max_out, unit, pos_label,
                mirror_x=False, mirror_y=False, enabled=enabled,
            )
            self.neg_canvas = _HalfCurveCanvas(
                cfg["neg_points"], max_in, neg_max_out, unit, neg_label,
                mirror_x=False, mirror_y=True, enabled=enabled,
            )
            pair_layout.addWidget(self.pos_canvas, 1)
            pair_layout.addWidget(self.neg_canvas, 1)
            root.addLayout(pair_layout, 1)

        self.neg_canvas.points_modified.connect(lambda: self._on_side_modified("neg"))
        self.pos_canvas.points_modified.connect(lambda: self._on_side_modified("pos"))

    def _on_side_modified(self, side: str):
        if side == "neg":
            pts = self.neg_canvas.get_points()
            self._cfg["neg_points"] = pts
            if self.chk_sym.isChecked():
                self._cfg["pos_points"] = copy.deepcopy(pts)
                self.pos_canvas.set_data(pts, self.chk_enable.isChecked())
        else:
            pts = self.pos_canvas.get_points()
            self._cfg["pos_points"] = pts
            if self.chk_sym.isChecked():
                self._cfg["neg_points"] = copy.deepcopy(pts)
                self.neg_canvas.set_data(pts, self.chk_enable.isChecked())
        self.changed.emit(self.key, copy.deepcopy(self._cfg))

    def _on_header_changed(self):
        enabled = self.chk_enable.isChecked()
        self._cfg["enabled"] = enabled
        self._cfg["invert"] = self.chk_invert.isChecked()
        self.neg_canvas.set_data(self._cfg["neg_points"], enabled)
        self.pos_canvas.set_data(self._cfg["pos_points"], enabled)
        self.changed.emit(self.key, copy.deepcopy(self._cfg))

    def _on_reset(self):
        self.load_config(self._default_cfg)
        self.changed.emit(self.key, copy.deepcopy(self._cfg))

    def set_labels(self, title: str, neg_label: str, pos_label: str):
        self._lbl_title.setText(title)
        self.chk_enable.setText(tr("chk_enable"))
        self.chk_invert.setText(tr("chk_invert"))
        self.chk_sym.setText(tr("chk_sym"))
        self.btn_reset.setText(tr("btn_reset"))
        self.neg_canvas.set_side_label(neg_label)
        self.pos_canvas.set_side_label(pos_label)

    def load_config(self, cfg: dict):
        self._cfg = copy.deepcopy(cfg)
        enabled = cfg.get("enabled", True)
        self.chk_enable.blockSignals(True)
        self.chk_invert.blockSignals(True)
        self.chk_enable.setChecked(enabled)
        self.chk_invert.setChecked(cfg.get("invert", False))
        self.chk_enable.blockSignals(False)
        self.chk_invert.blockSignals(False)
        self.neg_canvas.set_data(cfg["neg_points"], enabled)
        self.pos_canvas.set_data(cfg["pos_points"], enabled)

    def set_live(self, raw_val: float, out_val: float):
        if raw_val >= 0.0:
            self.pos_canvas.set_live_point(raw_val, out_val)
            self.neg_canvas.set_live_point(None, None)
        else:
            self.pos_canvas.set_live_point(None, None)
            self.neg_canvas.set_live_point(raw_val, out_val)


DEFAULT_PROFILE_NAME = "기본 (Default)"
COMMON_GAME_PRESETS = [
    "DCS",
    "IL-2",
    "FS2024",
    "MSFS 2020",
    "X-Plane",
    "War Thunder",
    "Falcon BMS",
]


def load_all_supported_apps() -> List[str]:
    """Load all connectable app names from the bundled FreeTrack CSV plus common sim presets."""
    seen = {DEFAULT_PROFILE_NAME.lower()}
    ordered: List[str] = [DEFAULT_PROFILE_NAME]

    # Put common flight simulators right after Default for quick access
    for name in COMMON_GAME_PRESETS:
        key = name.lower()
        if key not in seen:
            seen.add(key)
            ordered.append(name)

    # Locate facetracknoir supported games.csv (works both from source and PyInstaller --onefile)
    candidates: List[Path] = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "freetrack" / "facetracknoir supported games.csv")
    candidates.append(Path(__file__).resolve().parent / "freetrack" / "facetracknoir supported games.csv")

    csv_names: List[str] = []
    for csv_path in candidates:
        if not csv_path.exists():
            continue
        try:
            with csv_path.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    parts = line.rstrip("\r\n").split(";")
                    if len(parts) != 8:
                        continue
                    # Skip header row
                    if parts[0].strip().lower() == "no":
                        continue
                    name = parts[1].strip()
                    if not name:
                        continue
                    key = name.lower()
                    if key not in seen:
                        seen.add(key)
                        csv_names.append(name)
            break
        except OSError:
            continue

    csv_names.sort(key=lambda s: s.lower())
    ordered.extend(csv_names)
    return ordered


class CurvesTabWidget(QWidget):
    """FaceTrackNoIR-style Curves tab with per-app curve profiles, auto-switching, and joined dual curves."""

    curves_changed = Signal()

    def __init__(
        self,
        mapper: CurveMapper,
        profiles: Optional[Dict[str, Dict[str, dict]]] = None,
        active_profile: str = DEFAULT_PROFILE_NAME,
        game_profile_map: Optional[Dict[str, str]] = None,
        auto_switch_game: bool = True,
        parent=None,
    ):
        super().__init__(parent)
        self.mapper = mapper
        self._defaults = default_curves_dict()
        self._cards: Dict[str, DualAxisCurveCard] = {}

        # Initialize profile dictionary (always contains Default)
        self._profiles: Dict[str, Dict[str, dict]] = {}
        if isinstance(profiles, dict) and profiles:
            for name, pdata in profiles.items():
                if isinstance(pdata, dict):
                    self._profiles[str(name)] = copy.deepcopy(pdata)
        if DEFAULT_PROFILE_NAME not in self._profiles:
            self._profiles[DEFAULT_PROFILE_NAME] = copy.deepcopy(self.mapper.to_dict())

        self._active_profile = active_profile if active_profile in self._profiles else DEFAULT_PROFILE_NAME
        self._running_app = ""
        self.mapper.load_dict(self._profiles[self._active_profile])

        # Per-app profile bindings: {app_keyword: profile_name}
        self._game_map: Dict[str, str] = {}
        if isinstance(game_profile_map, dict):
            for gk, pn in game_profile_map.items():
                if isinstance(gk, str) and isinstance(pn, str) and pn in self._profiles:
                    self._game_map[gk] = pn
        # Ensure every non-default saved profile also maps to its own app name
        for pname in self._profiles:
            if pname != DEFAULT_PROFILE_NAME and pname not in self._game_map:
                self._game_map[pname] = pname

        root = QVBoxLayout(self)
        root.setSpacing(6)

        # Row 1: App / Curve Profile bar
        prof_bar = QHBoxLayout()
        self.lbl_profile_title = QLabel(tr("curve_profile_lbl"))
        prof_bar.addWidget(self.lbl_profile_title)

        self.cmb_profile = QComboBox()
        self.cmb_profile.setMinimumWidth(175)
        self.cmb_profile.currentTextChanged.connect(self._on_profile_selected)
        prof_bar.addWidget(self.cmb_profile)

        self.btn_save = QPushButton(tr("btn_save"))
        self.btn_save.clicked.connect(self._on_save_profile)
        prof_bar.addWidget(self.btn_save)

        self.btn_save_as = QPushButton(tr("btn_save_as"))
        self.btn_save_as.clicked.connect(self._on_save_as_profile)
        prof_bar.addWidget(self.btn_save_as)

        self.btn_delete = QPushButton(tr("btn_delete"))
        self.btn_delete.clicked.connect(self._on_delete_profile)
        prof_bar.addWidget(self.btn_delete)

        prof_bar.addStretch(1)

        self.btn_revert_default = QPushButton(tr("btn_revert_default"))
        self.btn_revert_default.setToolTip(tr("btn_revert_default_tip"))
        self.btn_revert_default.clicked.connect(self._on_revert_to_user_default)
        prof_bar.addWidget(self.btn_revert_default)

        self.btn_reset_all = QPushButton(tr("btn_reset_cur"))
        self.btn_reset_all.clicked.connect(self._on_reset_all)
        prof_bar.addWidget(self.btn_reset_all)
        root.addLayout(prof_bar)

        # Row 2: Per-app automatic detection & assignment bar
        game_bar = QHBoxLayout()
        self.chk_auto_game = QCheckBox(tr("chk_auto_app"))
        self.chk_auto_game.setChecked(auto_switch_game)
        self.chk_auto_game.stateChanged.connect(lambda: self.curves_changed.emit())
        game_bar.addWidget(self.chk_auto_game)

        self.lbl_target_app = QLabel(tr("lbl_target_app"))
        game_bar.addWidget(self.lbl_target_app)
        self.cmb_game_key = QComboBox()
        self.cmb_game_key.setEditable(False)
        self.cmb_game_key.setMinimumWidth(200)
        for app_name in load_all_supported_apps():
            self.cmb_game_key.addItem(app_name)
        self.cmb_game_key.currentTextChanged.connect(self._on_target_app_selected)
        game_bar.addWidget(self.cmb_game_key)

        self.btn_bind_game = QPushButton(tr("btn_bind_app"))
        self.btn_bind_game.clicked.connect(self._on_bind_game_profile)
        game_bar.addWidget(self.btn_bind_game)

        self.cmb_game_rules = QComboBox()
        self.cmb_game_rules.setMinimumWidth(165)
        self.cmb_game_rules.setPlaceholderText(tr("app_rules_placeholder"))
        game_bar.addWidget(self.cmb_game_rules, 1)

        self.btn_unbind_game = QPushButton(tr("btn_unlink_app"))
        self.btn_unbind_game.clicked.connect(self._on_unbind_game_profile)
        game_bar.addWidget(self.btn_unbind_game)

        self.led_game = LedIndicator(diameter=13)
        game_bar.addWidget(self.led_game)

        self.lbl_game_icon = QLabel()
        self.lbl_game_icon.setFixedSize(18, 18)
        self.lbl_game_icon.setScaledContents(True)
        self.lbl_game_icon.hide()
        game_bar.addWidget(self.lbl_game_icon)

        self.lbl_detected_game = QLabel(tr("app_none"))
        self.lbl_detected_game.setStyleSheet("color: #94A3B8; font-weight: bold;")
        game_bar.addWidget(self.lbl_detected_game)
        root.addLayout(game_bar)

        self.lbl_hint = QLabel(tr("curve_hint"))
        self.lbl_hint.setStyleSheet("color: #94A3B8;")
        root.addWidget(self.lbl_hint)

        self.sub_tabs = QTabWidget()

        # Sub-tab 1: Rotations
        rot_page = QWidget()
        rot_grid = QGridLayout(rot_page)
        rot_grid.setSpacing(8)

        yaw_card = DualAxisCurveCard(
            "yaw", tr("curve_yaw"), "°", "horizontal", tr("side_left"), tr("side_right"),
            self.mapper.get_axis("yaw"), self._defaults["yaw"],
        )
        roll_card = DualAxisCurveCard(
            "roll", tr("curve_roll"), "°", "horizontal", tr("side_left"), tr("side_right"),
            self.mapper.get_axis("roll"), self._defaults["roll"],
        )
        pitch_card = DualAxisCurveCard(
            "pitch", tr("curve_pitch"), "°", "vertical", tr("side_down"), tr("side_up"),
            self.mapper.get_axis("pitch"), self._defaults["pitch"],
        )

        for card in (yaw_card, roll_card, pitch_card):
            card.changed.connect(self._on_axis_changed)
            self._cards[card.key] = card

        rot_grid.addWidget(yaw_card, 0, 0)
        rot_grid.addWidget(roll_card, 1, 0)
        rot_grid.addWidget(pitch_card, 0, 1, 2, 1)
        rot_grid.setColumnStretch(0, 3)
        rot_grid.setColumnStretch(1, 2)
        self.sub_tabs.addTab(rot_page, tr("subtab_rot"))

        # Sub-tab 2: Translations
        trans_page = QWidget()
        trans_grid = QGridLayout(trans_page)
        trans_grid.setSpacing(8)

        x_card = DualAxisCurveCard(
            "x", tr("curve_x"), "cm", "horizontal", tr("side_left"), tr("side_right"),
            self.mapper.get_axis("x"), self._defaults["x"],
        )
        z_card = DualAxisCurveCard(
            "z", tr("curve_z"), "cm", "horizontal", tr("side_back"), tr("side_fwd"),
            self.mapper.get_axis("z"), self._defaults["z"],
        )
        y_card = DualAxisCurveCard(
            "y", tr("curve_y"), "cm", "vertical", tr("side_down"), tr("side_up"),
            self.mapper.get_axis("y"), self._defaults["y"],
        )

        for card in (x_card, z_card, y_card):
            card.changed.connect(self._on_axis_changed)
            self._cards[card.key] = card

        trans_grid.addWidget(x_card, 0, 0)
        trans_grid.addWidget(z_card, 1, 0)
        trans_grid.addWidget(y_card, 0, 1, 2, 1)
        trans_grid.setColumnStretch(0, 3)
        trans_grid.setColumnStretch(1, 2)
        self.sub_tabs.addTab(trans_page, tr("subtab_trans"))

        root.addWidget(self.sub_tabs, 1)
        self._refresh_profile_combo()
        self._refresh_game_rules_combo()
        self._sync_target_app_combo()
        self._update_revert_button_state()

    def retranslate_ui(self):
        self.lbl_profile_title.setText(tr("curve_profile_lbl"))
        self.btn_save.setText(tr("btn_save"))
        self.btn_save_as.setText(tr("btn_save_as"))
        self.btn_delete.setText(tr("btn_delete"))
        self.btn_revert_default.setText(tr("btn_revert_default"))
        self.btn_revert_default.setToolTip(tr("btn_revert_default_tip"))
        self.btn_reset_all.setText(tr("btn_reset_cur"))
        self.chk_auto_game.setText(tr("chk_auto_app"))
        self.lbl_target_app.setText(tr("lbl_target_app"))
        self.btn_bind_game.setText(tr("btn_bind_app"))
        self.cmb_game_rules.setPlaceholderText(tr("app_rules_placeholder"))
        self.btn_unbind_game.setText(tr("btn_unlink_app"))
        self.lbl_hint.setText(tr("curve_hint"))
        self.sub_tabs.setTabText(0, tr("subtab_rot"))
        self.sub_tabs.setTabText(1, tr("subtab_trans"))
        self._cards["yaw"].set_labels(tr("curve_yaw"), tr("side_left"), tr("side_right"))
        self._cards["roll"].set_labels(tr("curve_roll"), tr("side_left"), tr("side_right"))
        self._cards["pitch"].set_labels(tr("curve_pitch"), tr("side_down"), tr("side_up"))
        self._cards["x"].set_labels(tr("curve_x"), tr("side_left"), tr("side_right"))
        self._cards["z"].set_labels(tr("curve_z"), tr("side_back"), tr("side_fwd"))
        self._cards["y"].set_labels(tr("curve_y"), tr("side_down"), tr("side_up"))

    def get_profiles_state(self) -> Tuple[Dict[str, Dict[str, dict]], str, Dict[str, str], bool]:
        return (
            copy.deepcopy(self._profiles),
            self._active_profile,
            copy.deepcopy(self._game_map),
            self.chk_auto_game.isChecked(),
        )

    def _refresh_game_rules_combo(self):
        self.cmb_game_rules.clear()
        for gk, pn in sorted(self._game_map.items()):
            self.cmb_game_rules.addItem(f"{gk}  →  {pn}", gk)

    def _sync_target_app_combo(self):
        """Keep Target App dropdown synchronized with active profile / running app."""
        target = self._running_app or self._active_profile or DEFAULT_PROFILE_NAME
        self.cmb_game_key.blockSignals(True)
        if self.cmb_game_key.findText(target) < 0:
            self.cmb_game_key.addItem(target)
        idx = self.cmb_game_key.findText(target)
        if idx >= 0:
            self.cmb_game_key.setCurrentIndex(idx)
        # Lock dropdown as read-only while a running/connected app is detected
        self.cmb_game_key.setEnabled(not bool(self._running_app))
        self.cmb_game_key.blockSignals(False)

    def _update_revert_button_state(self):
        is_app_selected = self._active_profile != DEFAULT_PROFILE_NAME
        self.btn_revert_default.setEnabled(is_app_selected)

    def _on_target_app_selected(self, app_name: str):
        if self._running_app or not app_name:
            return
        if app_name == DEFAULT_PROFILE_NAME:
            target_profile = DEFAULT_PROFILE_NAME
        else:
            # Find existing linked/matching profile, or initialize one from user's Default
            target_profile = self._game_map.get(app_name)
            if not target_profile or target_profile not in self._profiles:
                if app_name in self._profiles:
                    target_profile = app_name
                else:
                    target_profile = app_name
                    base = self._profiles.get(DEFAULT_PROFILE_NAME, default_curves_dict())
                    self._profiles[target_profile] = copy.deepcopy(base)
                self._game_map[app_name] = target_profile
                self._refresh_game_rules_combo()

        if target_profile != self._active_profile:
            self._active_profile = target_profile
            self.mapper.load_dict(self._profiles[target_profile])
            self._refresh_profile_combo()
            self._reload_all_cards()
            self._update_revert_button_state()
            self.curves_changed.emit()

    def _on_revert_to_user_default(self):
        """Override the currently selected app profile with the user's saved Default profile."""
        if self._active_profile == DEFAULT_PROFILE_NAME:
            return
        user_default = self._profiles.get(DEFAULT_PROFILE_NAME)
        if not user_default:
            return
        self._profiles[self._active_profile] = copy.deepcopy(user_default)
        self.mapper.load_dict(self._profiles[self._active_profile])
        self._reload_all_cards()
        self.curves_changed.emit()

    def _on_bind_game_profile(self):
        game_key = self.cmb_game_key.currentText().strip()
        if not game_key or game_key == DEFAULT_PROFILE_NAME:
            return
        # If no dedicated profile exists yet for this app, create one from user's Default
        if game_key not in self._profiles:
            base = self._profiles.get(DEFAULT_PROFILE_NAME, self.mapper.to_dict())
            self._profiles[game_key] = copy.deepcopy(base)
        self._active_profile = game_key
        self._game_map[game_key] = game_key
        self.mapper.load_dict(self._profiles[game_key])
        self._refresh_profile_combo()
        self._refresh_game_rules_combo()
        self._reload_all_cards()
        self._update_revert_button_state()
        idx = self.cmb_game_rules.findData(game_key)
        if idx >= 0:
            self.cmb_game_rules.setCurrentIndex(idx)
        self.curves_changed.emit()

    def set_game_led(self, led_state: str, text: str, icon_pixmap: Optional[QPixmap] = None):
        self.led_game.set_state(led_state)
        color_map = {"gray": "#94A3B8", "red": "#F87171", "green": "#4ADE80"}
        self.lbl_detected_game.setStyleSheet(f"color: {color_map.get(led_state, '#94A3B8')}; font-weight: bold;")
        self.lbl_detected_game.setText(text)
        if icon_pixmap is not None and not icon_pixmap.isNull():
            self.lbl_game_icon.setPixmap(icon_pixmap)
            self.lbl_game_icon.show()
        else:
            self.lbl_game_icon.clear()
            self.lbl_game_icon.hide()

    def _on_unbind_game_profile(self):
        gk = self.cmb_game_rules.currentData()
        if gk and gk in self._game_map:
            del self._game_map[gk]
            self._refresh_game_rules_combo()
            self.curves_changed.emit()

    def on_game_detected(self, game_name: str) -> Optional[str]:
        """
        Called when the currently running/connected app changes:
          - If an app is detected: select it, lock Target App dropdown as read-only,
            and load its saved dedicated curve (or copy from user's Default).
          - If no app is running (game_name == ''): re-enable Target App dropdown,
            select Default, and revert to the user's saved Default profile.
        """
        self._running_app = game_name or ""

        if not game_name:
            self.lbl_detected_game.setText(tr("app_none"))
            switched = None
            if self.chk_auto_game.isChecked() and self._active_profile != DEFAULT_PROFILE_NAME:
                self._active_profile = DEFAULT_PROFILE_NAME
                self.mapper.load_dict(self._profiles[DEFAULT_PROFILE_NAME])
                self._refresh_profile_combo()
                self._reload_all_cards()
                self.curves_changed.emit()
                switched = DEFAULT_PROFILE_NAME
            self._sync_target_app_combo()
            self._update_revert_button_state()
            return switched

        self.lbl_detected_game.setText(f"{tr('lbl_target_app')} {game_name}")
        if self.cmb_game_key.findText(game_name) < 0:
            self.cmb_game_key.addItem(game_name)

        if not self.chk_auto_game.isChecked():
            self._sync_target_app_combo()
            self._update_revert_button_state()
            return None

        gn_low = game_name.lower()

        # 1. Check explicit per-app bindings / saved app profiles (longest keyword first)
        target_profile: Optional[str] = None
        for gk in sorted(self._game_map.keys(), key=len, reverse=True):
            if gk.lower() in gn_low:
                cand = self._game_map[gk]
                if cand in self._profiles:
                    target_profile = cand
                    break

        if target_profile is None:
            for pname in sorted(self._profiles.keys(), key=len, reverse=True):
                if pname != DEFAULT_PROFILE_NAME and pname.lower() in gn_low:
                    target_profile = pname
                    break

        # 2. If this detected app has no dedicated profile yet, create & select one from user's Default
        if target_profile is None:
            target_profile = game_name
            base = self._profiles.get(DEFAULT_PROFILE_NAME, default_curves_dict())
            self._profiles[target_profile] = copy.deepcopy(base)
            self._game_map[target_profile] = target_profile
            self._refresh_game_rules_combo()

        switched = None
        if target_profile != self._active_profile:
            self._active_profile = target_profile
            self.mapper.load_dict(self._profiles[target_profile])
            self._refresh_profile_combo()
            self._reload_all_cards()
            self.curves_changed.emit()
            switched = target_profile

        self._sync_target_app_combo()
        self._update_revert_button_state()
        return switched

    def _refresh_profile_combo(self):
        self.cmb_profile.blockSignals(True)
        self.cmb_profile.clear()
        for name in self._profiles:
            self.cmb_profile.addItem(name)
        idx = self.cmb_profile.findText(self._active_profile)
        if idx >= 0:
            self.cmb_profile.setCurrentIndex(idx)
        self.cmb_profile.blockSignals(False)

    def _reload_all_cards(self):
        for key, card in self._cards.items():
            card.load_config(self.mapper.get_axis(key))

    def _on_profile_selected(self, name: str):
        if not name or name not in self._profiles:
            return
        self._active_profile = name
        self.mapper.load_dict(self._profiles[name])
        self._reload_all_cards()
        if not self._running_app:
            self._sync_target_app_combo()
        self._update_revert_button_state()
        self.curves_changed.emit()

    def _on_save_profile(self):
        self._profiles[self._active_profile] = self.mapper.to_dict()
        self.curves_changed.emit()

    def _on_save_as_profile(self):
        name, ok = QInputDialog.getText(
            self,
            tr("dlg_new_prof_title"),
            tr("dlg_new_prof_msg"),
        )
        name = name.strip()
        if not ok or not name:
            return
        self._profiles[name] = self.mapper.to_dict()
        self._active_profile = name
        if name != DEFAULT_PROFILE_NAME:
            self._game_map[name] = name
        self._refresh_profile_combo()
        self._refresh_game_rules_combo()
        self._sync_target_app_combo()
        self._update_revert_button_state()
        self.curves_changed.emit()

    def _on_delete_profile(self):
        if self._active_profile == DEFAULT_PROFILE_NAME or len(self._profiles) <= 1:
            QMessageBox.information(self, tr("dlg_del_prof_title"), tr("dlg_del_prof_msg"))
            return
        del self._profiles[self._active_profile]
        # Remove game rules pointing to deleted profile
        self._game_map = {gk: pn for gk, pn in self._game_map.items() if pn != self._active_profile}
        self._active_profile = DEFAULT_PROFILE_NAME if DEFAULT_PROFILE_NAME in self._profiles else next(iter(self._profiles))
        self.mapper.load_dict(self._profiles[self._active_profile])
        self._refresh_profile_combo()
        self._refresh_game_rules_combo()
        self._reload_all_cards()
        self._sync_target_app_combo()
        self._update_revert_button_state()
        self.curves_changed.emit()

    def _on_axis_changed(self, key: str, cfg: dict):
        self.mapper.set_axis(key, cfg)
        # Auto-save edits directly to the currently selected app profile!
        self._profiles[self._active_profile] = self.mapper.to_dict()
        if self._active_profile != DEFAULT_PROFILE_NAME and self._active_profile not in self._game_map:
            self._game_map[self._active_profile] = self._active_profile
            self._refresh_game_rules_combo()
        self.curves_changed.emit()

    def _on_reset_all(self):
        self.mapper.reset_all()
        self._profiles[self._active_profile] = self.mapper.to_dict()
        self._reload_all_cards()
        self.curves_changed.emit()

    def update_live_dots(
        self,
        raw_x: float, raw_y: float, raw_z: float,
        raw_yaw: float, raw_pitch: float, raw_roll: float,
        out_x: float, out_y: float, out_z: float,
        out_yaw: float, out_pitch: float, out_roll: float,
    ):
        self._cards["x"].set_live(raw_x, out_x)
        self._cards["y"].set_live(raw_y, out_y)
        self._cards["z"].set_live(raw_z, out_z)
        self._cards["yaw"].set_live(raw_yaw, out_yaw)
        self._cards["pitch"].set_live(raw_pitch, out_pitch)
        self._cards["roll"].set_live(raw_roll, out_roll)
