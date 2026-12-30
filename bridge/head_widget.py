"""Lightweight pure-QPainter 3D human head widget (no OpenGL/extra deps required)."""

import math
from typing import List, Tuple

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QBrush, QColor, QLinearGradient, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

Vec3 = Tuple[float, float, float]
Face = Tuple[List[int], Tuple[int, int, int], bool]  # (vertex indices, base RGB, double_sided)


def _rot_xyz(v: Vec3, yaw_deg: float, pitch_deg: float, roll_deg: float) -> Vec3:
    """
    Rotate a 3D point in viewer space:
      +X = screen right, +Y = screen up, +Z = toward viewer (front of face)
    Matches typical flight-sim head tracking:
      Yaw   + -> look left
      Pitch + -> look up
      Roll  + -> tilt right ear down
    """
    x, y, z = v

    # Roll around Z (front-back axis)
    rr = math.radians(-roll_deg)
    cr, sr = math.cos(rr), math.sin(rr)
    x, y = x * cr - y * sr, x * sr + y * cr

    # Pitch around X (left-right axis)
    rp = math.radians(-pitch_deg)
    cp, sp = math.cos(rp), math.sin(rp)
    y, z = y * cp - z * sp, y * sp + z * cp

    # Yaw around Y (vertical axis)
    ry = math.radians(-yaw_deg)
    cy, sy = math.cos(ry), math.sin(ry)
    x, z = x * cy + z * sy, -x * sy + z * cy

    return (x, y, z)


def _sub(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _cross(a: Vec3, b: Vec3) -> Vec3:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _norm(v: Vec3) -> Vec3:
    l = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if l < 1e-8:
        return (0.0, 0.0, 1.0)
    return (v[0] / l, v[1] / l, v[2] / l)


def _dot(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


class _MeshBuilder:
    def __init__(self):
        self.verts: List[Vec3] = []
        self.faces: List[Face] = []

    def add_vert(self, v: Vec3) -> int:
        self.verts.append(v)
        return len(self.verts) - 1

    def add_box(
        self,
        cx: float, cy: float, cz: float,
        sx: float, sy: float, sz: float,
        color: Tuple[int, int, int],
    ):
        hx, hy, hz = sx * 0.5, sy * 0.5, sz * 0.5
        base = len(self.verts)
        for dx, dy, dz in [
            (-hx, -hy, -hz), (hx, -hy, -hz), (hx, hy, -hz), (-hx, hy, -hz),
            (-hx, -hy,  hz), (hx, -hy,  hz), (hx, hy,  hz), (-hx, hy,  hz),
        ]:
            self.verts.append((cx + dx, cy + dy, cz + dz))
        quads = [
            [4, 5, 6, 7],  # front (+Z)
            [1, 0, 3, 2],  # back  (-Z)
            [5, 1, 2, 6],  # right (+X)
            [0, 4, 7, 3],  # left  (-X)
            [7, 6, 2, 3],  # top   (+Y)
            [0, 1, 5, 4],  # bottom(-Y)
        ]
        for q in quads:
            self.faces.append(([base + i for i in q], color, False))

    def add_ellipsoid(
        self,
        cx: float, cy: float, cz: float,
        rx: float, ry: float, rz: float,
        stacks: int, slices: int,
        color_fn,
    ):
        grid: List[List[int]] = []
        for i in range(stacks + 1):
            phi = -math.pi * 0.5 + math.pi * (i / stacks)
            cphi = math.cos(phi)
            sphi = math.sin(phi)
            row = []
            for j in range(slices):
                theta = 2.0 * math.pi * (j / slices)
                ct = math.cos(theta)
                st = math.sin(theta)
                # Slightly taper lower half for a natural human jawline
                jaw_taper = 1.0
                if sphi < -0.15:
                    jaw_taper = 1.0 - 0.18 * ((-sphi - 0.15) / 0.85)
                x = cx + rx * cphi * st * jaw_taper
                y = cy + ry * sphi
                z = cz + rz * cphi * ct * (0.94 if sphi < -0.25 else 1.0)
                row.append(self.add_vert((x, y, z)))
            grid.append(row)

        for i in range(stacks):
            for j in range(slices):
                jn = (j + 1) % slices
                a = grid[i][j]
                b = grid[i][jn]
                c = grid[i + 1][jn]
                d = grid[i + 1][j]
                # Average position to pick color (visor / hair / skin)
                va, vb, vc, vd = self.verts[a], self.verts[b], self.verts[c], self.verts[d]
                mx = (va[0] + vb[0] + vc[0] + vd[0]) * 0.25
                my = (va[1] + vb[1] + vc[1] + vd[1]) * 0.25
                mz = (va[2] + vb[2] + vc[2] + vd[2]) * 0.25
                color = color_fn(mx, my, mz)
                self.faces.append(([a, b, c, d], color, False))

    def add_cylinder_y(
        self,
        cx: float, y0: float, y1: float, cz: float,
        rx: float, rz: float,
        slices: int,
        color: Tuple[int, int, int],
    ):
        bot = []
        top = []
        for j in range(slices):
            theta = 2.0 * math.pi * (j / slices)
            x = cx + rx * math.sin(theta)
            z = cz + rz * math.cos(theta)
            bot.append(self.add_vert((x, y0, z)))
            top.append(self.add_vert((x, y1, z)))
        for j in range(slices):
            jn = (j + 1) % slices
            self.faces.append(([bot[j], bot[jn], top[jn], top[j]], color, False))

    def add_cylinder_x(
        self,
        x0: float, x1: float, cy: float, cz: float,
        ry: float, rz: float,
        slices: int,
        color: Tuple[int, int, int],
    ):
        left = []
        right = []
        for j in range(slices):
            theta = 2.0 * math.pi * (j / slices)
            y = cy + ry * math.sin(theta)
            z = cz + rz * math.cos(theta)
            left.append(self.add_vert((x0, y, z)))
            right.append(self.add_vert((x1, y, z)))
        for j in range(slices):
            jn = (j + 1) % slices
            self.faces.append(([left[j], left[jn], right[jn], right[j]], color, False))
        # Caps
        self.faces.append((list(reversed(left)), color, False))
        self.faces.append((right, color, False))


def _build_pilot_head() -> Tuple[List[Vec3], List[Face]]:
    mb = _MeshBuilder()

    SKIN = (224, 184, 154)
    HAIR = (56, 65, 82)
    VISOR = (34, 139, 230)
    VISOR_FRAME = (30, 41, 59)
    HEADSET = (42, 51, 66)
    CUSHION = (28, 34, 46)
    NOSE = (212, 166, 136)

    def head_color(_x: float, y: float, z: float) -> Tuple[int, int, int]:
        # Hair / helmet top & back
        if y > 0.36 or (z < -0.18 and y > -0.25):
            return HAIR
        # Subtle visor/goggle band on upper front face
        if z > 0.35 and 0.04 <= y <= 0.34:
            return VISOR
        return SKIN

    # Main cranium + face
    mb.add_ellipsoid(0.0, 0.08, 0.0, 0.72, 0.90, 0.80, stacks=14, slices=22, color_fn=head_color)

    # Neck
    mb.add_cylinder_y(0.0, -1.08, -0.58, -0.06, 0.30, 0.32, slices=14, color=(198, 160, 132))

    # Sculpted nose (clear forward pointer!)
    nose_base = len(mb.verts)
    mb.add_vert((-0.11, -0.12, 0.72))   # 0 left bottom
    mb.add_vert(( 0.11, -0.12, 0.72))   # 1 right bottom
    mb.add_vert(( 0.00,  0.14, 0.76))   # 2 bridge top
    mb.add_vert(( 0.00, -0.08, 1.00))   # 3 tip
    mb.faces.append(([nose_base + 0, nose_base + 3, nose_base + 2], NOSE, False))
    mb.faces.append(([nose_base + 3, nose_base + 1, nose_base + 2], NOSE, False))
    mb.faces.append(([nose_base + 0, nose_base + 1, nose_base + 3], (182, 136, 108), False))

    # Aviation visor bar across eyes (extra crisp silhouette)
    mb.add_box(0.0, 0.19, 0.74, 1.02, 0.24, 0.16, VISOR_FRAME)
    mb.add_box(0.0, 0.19, 0.81, 0.94, 0.18, 0.06, VISOR)

    # Left & Right headset ear cups
    mb.add_cylinder_x(-0.88, -0.68, 0.02, -0.04, 0.30, 0.30, slices=16, color=CUSHION)
    mb.add_cylinder_x(-0.98, -0.86, 0.02, -0.04, 0.23, 0.23, slices=14, color=HEADSET)
    mb.add_cylinder_x( 0.68,  0.88, 0.02, -0.04, 0.30, 0.30, slices=16, color=CUSHION)
    mb.add_cylinder_x( 0.86,  0.98, 0.02, -0.04, 0.23, 0.23, slices=14, color=HEADSET)

    # Headband arch connecting ear cups over the top
    arch_pts = 10
    for i in range(arch_pts):
        t0 = -math.pi * 0.48 + math.pi * 0.96 * (i / arch_pts)
        t1 = -math.pi * 0.48 + math.pi * 0.96 * ((i + 1) / arch_pts)
        x0, y0 = 0.84 * math.sin(t0), 0.04 + 1.02 * math.cos(t0)
        x1, y1 = 0.84 * math.sin(t1), 0.04 + 1.02 * math.cos(t1)
        mb.add_box((x0 + x1) * 0.5, (y0 + y1) * 0.5, -0.04, abs(x1 - x0) + 0.09, abs(y1 - y0) + 0.11, 0.20, HEADSET)

    # Subtle boom mic arm on left ear cup (gives flight-sim character)
    mb.add_box(-0.76, -0.22, 0.42, 0.06, 0.06, 0.82, (64, 74, 92))
    mb.add_box(-0.46, -0.26, 0.78, 0.62, 0.05, 0.05, (64, 74, 92))

    # Mouth line box
    mb.add_box(0.0, -0.32, 0.68, 0.34, 0.04, 0.06, (168, 108, 96))

    return mb.verts, mb.faces


class Head3DWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._verts, self._faces = _build_pilot_head()
        self._x = 0.0
        self._y = 0.0
        self._z = 0.0
        self._yaw = 0.0
        self._pitch = 0.0
        self._roll = 0.0
        self._connected = False
        self._cam_enabled = False
        self._cam_detected = False
        self._state_color = QColor("#64748B")
        self.setMinimumSize(300, 250)

    def set_pose(self, x: float, y: float, z: float, yaw: float, pitch: float, roll: float):
        self._x = x
        self._y = y
        self._z = z
        self._yaw = yaw
        self._pitch = pitch
        self._roll = roll
        self.update()

    def set_webcam_state(self, enabled: bool, detected: bool):
        self._cam_enabled = enabled
        self._cam_detected = detected
        self.update()

    def set_connection_state(self, state: str):
        self._connected = state in ("usb", "ble")
        colors = {
            "usb": QColor("#22C55E"),
            "ble": QColor("#3B82F6"),
            "connecting": QColor("#F59E0B"),
            "disconnected": QColor("#64748B"),
        }
        self._state_color = colors.get(state, colors["disconnected"])
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        w, h = self.width(), self.height()

        # Subtle dark aviation-instrument viewport background
        bg = QLinearGradient(0, 0, 0, h)
        bg.setColorAt(0.0, QColor("#0F172A"))
        bg.setColorAt(1.0, QColor("#1E293B"))
        painter.setPen(QPen(QColor("#334155"), 1.2))
        painter.setBrush(QBrush(bg))
        painter.drawRoundedRect(1, 1, w - 2, h - 2, 10, 10)

        cx = w * 0.5
        hud_reserve = 68 if self._cam_enabled else 40
        cy = (h - hud_reserve) * 0.52

        # Compact, fixed base head scale so 6DoF X/Y/Z travel has plenty of room
        base_scale = min(54.0, min(w, h - hud_reserve) * 0.22)
        cam_dist = 5.2

        def proj(px: float, py: float, pz: float) -> QPointF:
            z_clamped = min(cam_dist - 1.2, pz)
            f = cam_dist / (cam_dist - z_clamped)
            return QPointF(cx + px * base_scale * f, cy - py * base_scale * f)

        # Draw 3D perspective cockpit reference box so X, Y, Z depth/pan are crystal clear
        bx, by, bz = 2.4, 1.65, 1.8
        box_pen = QPen(QColor(148, 163, 184, 48), 1.0)
        grid_pen = QPen(QColor(148, 163, 184, 26), 1.0, Qt.DashLine)
        painter.setBrush(Qt.NoBrush)

        # Back wall (-bz) & Front frame (+bz) + connecting depth edges
        corners_back = [
            proj(-bx, -by, -bz), proj(bx, -by, -bz),
            proj(bx,  by, -bz),  proj(-bx,  by, -bz),
        ]
        corners_front = [
            proj(-bx, -by, bz), proj(bx, -by, bz),
            proj(bx,  by, bz),  proj(-bx,  by, bz),
        ]
        painter.setPen(box_pen)
        for i in range(4):
            painter.drawLine(corners_back[i], corners_back[(i + 1) % 4])
            painter.drawLine(corners_back[i], corners_front[i])

        # Subtle floor grid at y = -by for X / Z depth perception
        painter.setPen(grid_pen)
        for gx in (-1.2, 0.0, 1.2):
            painter.drawLine(proj(gx, -by, -bz), proj(gx, -by, bz))
        for gz in (-0.9, 0.0, 0.9):
            painter.drawLine(proj(-bx, -by, gz), proj(bx, -by, gz))

        # Back wall center crosshair
        painter.drawLine(proj(-bx, 0.0, -bz), proj(bx, 0.0, -bz))
        painter.drawLine(proj(0.0, -by, -bz), proj(0.0, by, -bz))

        # Generous 6DoF translation inside the 3D cockpit box
        tx = max(-bx * 0.82, min(bx * 0.82, self._x * 0.085))
        ty = max(-by * 0.72, min(by * 0.72, self._y * 0.075))
        tz = max(-bz * 0.85, min(bz * 0.85, self._z * 0.080))

        # Floor shadow under the head (moves with X and Z!)
        shadow_pt = proj(tx, -by, tz)
        shadow_scale = cam_dist / (cam_dist - min(cam_dist - 1.2, tz))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(2, 6, 23, 130))
        painter.drawEllipse(
            shadow_pt,
            base_scale * 0.55 * shadow_scale,
            base_scale * 0.18 * shadow_scale,
        )

        # Origin dot (0,0,0) + live tether line to current (X, Y, Z) position
        origin_pt = proj(0.0, 0.0, 0.0)
        head_pt = proj(tx, ty, tz)
        painter.setPen(QPen(QColor(56, 189, 248, 130), 1.4, Qt.DotLine))
        painter.drawLine(origin_pt, head_pt)
        painter.setBrush(QColor(148, 163, 184, 140))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(origin_pt, 3.0, 3.0)

        # Apply 3DoF rotation + 6DoF translation to compact head vertices
        head_size = 0.78
        rot_verts: List[Vec3] = []
        for v in self._verts:
            rx, ry, rz = _rot_xyz(
                (v[0] * head_size, v[1] * head_size, v[2] * head_size),
                self._yaw,
                self._pitch,
                self._roll,
            )
            rot_verts.append((rx + tx, ry + ty, rz + tz))

        # Key light (upper-left-front) and fill light (right)
        light_dir = _norm((-0.45, 0.60, 0.85))
        fill_dir = _norm((0.65, 0.10, 0.35))

        draw_list = []
        for idx_list, base_rgb, double_sided in self._faces:
            pts3 = [rot_verts[i] for i in idx_list]
            e1 = _sub(pts3[1], pts3[0])
            e2 = _sub(pts3[2], pts3[0])
            normal = _norm(_cross(e1, e2))

            # Backface culling
            if not double_sided and normal[2] <= -0.02:
                continue

            avg_z = sum(p[2] for p in pts3) / len(pts3)

            # Lambertian diffuse + ambient + soft rim light
            diff = max(0.0, _dot(normal, light_dir))
            fill = max(0.0, _dot(normal, fill_dir)) * 0.25
            rim = max(0.0, 1.0 - abs(normal[2])) * 0.18
            shade = min(1.18, 0.30 + diff * 0.72 + fill + rim)

            r = min(255, int(base_rgb[0] * shade))
            g = min(255, int(base_rgb[1] * shade))
            b = min(255, int(base_rgb[2] * shade))

            poly = QPolygonF()
            for x, y, z in pts3:
                poly.append(proj(x, y, z))

            draw_list.append((avg_z, poly, QColor(r, g, b)))

        # Painter's algorithm (far -> near)
        draw_list.sort(key=lambda item: item[0])

        for _z, poly, color in draw_list:
            painter.setBrush(color)
            painter.setPen(QPen(color.darker(118), 0.5))
            painter.drawPolygon(poly)

        # Dynamic live HUD bars along the bottom of the 3D viewport
        hud_h = 26
        hud_gap = 6
        hud_margin = 10
        pill_w = (w - hud_margin * 4) / 3.0

        font = painter.font()
        font.setPointSize(8 if self._cam_enabled else 9)
        font.setBold(True)
        painter.setFont(font)

        def draw_row(y_pos: float, items, unit: str):
            for i, (label, val) in enumerate(items):
                px = hud_margin + i * (pill_w + hud_margin)
                painter.setBrush(QColor(15, 23, 42, 200))
                painter.setPen(QPen(QColor(71, 85, 105, 180), 1.0))
                painter.drawRoundedRect(px, y_pos, pill_w, hud_h, 6, 6)

                painter.setPen(QColor("#94A3B8"))
                painter.drawText(
                    px + 8, y_pos, pill_w * 0.45, hud_h,
                    Qt.AlignLeft | Qt.AlignVCenter, label,
                )
                painter.setPen(QColor("#F8FAFC"))
                painter.drawText(
                    px, y_pos, pill_w - 8, hud_h,
                    Qt.AlignRight | Qt.AlignVCenter, f"{val:+5.1f}{unit}",
                )

        rot_items = [("YAW", self._yaw), ("PITCH", self._pitch), ("ROLL", self._roll)]
        if self._cam_enabled:
            pos_items = [("X", self._x), ("Y", self._y), ("Z", self._z)]
            row2_y = h - hud_h - hud_margin
            row1_y = row2_y - hud_h - hud_gap
            draw_row(row1_y, rot_items, "°")
            draw_row(row2_y, pos_items, "cm")
        else:
            row1_y = h - hud_h - hud_margin
            draw_row(row1_y, rot_items, "°")

        # Subtle status dot in top-right corner of the viewport
        painter.setBrush(self._state_color)
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QPointF(w - 16, 16), 5, 5)

        badge_font = painter.font()
        badge_font.setPointSize(8)
        badge_font.setBold(False)
        painter.setFont(badge_font)

        if self._cam_enabled:
            cam_text = "6DoF CAM: 추적 중" if self._cam_detected else "6DoF CAM: 대기"
            cam_col = QColor("#34D399") if self._cam_detected else QColor("#F59E0B")
            painter.setPen(cam_col)
            painter.drawText(12, 8, 160, 18, Qt.AlignLeft | Qt.AlignVCenter, cam_text)
        elif not self._connected:
            painter.setPen(QColor("#94A3B8"))
            painter.drawText(12, 8, 120, 18, Qt.AlignLeft | Qt.AlignVCenter, "3DoF 대기 중")

        painter.end()
