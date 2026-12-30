"""High-precision 6DoF webcam tracker using MediaPipe 478-landmark 3D Face Matrix + One-Euro Filter."""

import collections
import math
import sys
import threading
import time
from pathlib import Path
from typing import Deque, List, Optional, Tuple

import cv2
import mediapipe as mp
import numpy as np
from mediapipe.tasks import python as mp_python
from mediapipe.tasks.python import vision as mp_vision
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage

MODEL_FILENAME = "face_landmarker.task"

# Key facial contour / feature indices from MediaPipe 478-landmark topology for clean preview overlay
PREVIEW_LANDMARKS = [
    1,    # Nose tip
    33, 133, 159, 145,   # Right eye
    362, 263, 386, 374,  # Left eye
    61, 291, 13, 14,     # Mouth
    10, 152, 234, 454,   # Forehead, chin, cheeks
]


def _resolve_model_path() -> Optional[str]:
    candidates = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        meipass = Path(sys._MEIPASS)
        candidates.append(meipass / "models" / MODEL_FILENAME)
        candidates.append(meipass / MODEL_FILENAME)
    here = Path(__file__).resolve().parent
    candidates.append(here / "models" / MODEL_FILENAME)
    candidates.append(here / MODEL_FILENAME)
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def _open_camera(idx: int) -> Optional[cv2.VideoCapture]:
    for backend in (cv2.CAP_DSHOW, cv2.CAP_MSMF, cv2.CAP_ANY):
        cap = cv2.VideoCapture(idx, backend)
        if cap is not None and cap.isOpened():
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 320)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 240)
            cap.set(cv2.CAP_PROP_FPS, 60)
            return cap
        if cap is not None:
            cap.release()
    return None


def probe_cameras(max_index: int = 5) -> List[int]:
    """Quickly probe available camera indices on Windows."""
    found: List[int] = []
    for idx in range(max_index):
        cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
        if cap is not None and cap.isOpened():
            found.append(idx)
            cap.release()
    return found


class OneEuroFilter:
    """Standard VR/head-tracking One-Euro filter: zero jitter when still, near-zero lag when moving."""

    def __init__(self, min_cutoff: float = 1.2, beta: float = 0.08, d_cutoff: float = 1.0):
        self.min_cutoff = min_cutoff
        self.beta = beta
        self.d_cutoff = d_cutoff
        self._x_prev: Optional[float] = None
        self._dx_prev: float = 0.0
        self._t_prev: Optional[float] = None

    def reset(self, val: float = 0.0):
        self._x_prev = val
        self._dx_prev = 0.0
        self._t_prev = None

    @staticmethod
    def _alpha(cutoff: float, dt: float) -> float:
        tau = 1.0 / (2.0 * math.pi * cutoff)
        return 1.0 / (1.0 + tau / max(dt, 1e-4))

    def filter(self, x: float, t: float) -> float:
        if self._t_prev is None or self._x_prev is None:
            self._x_prev = x
            self._dx_prev = 0.0
            self._t_prev = t
            return x

        dt = max(1e-4, t - self._t_prev)
        self._t_prev = t

        dx = (x - self._x_prev) / dt
        a_d = self._alpha(self.d_cutoff, dt)
        dx_hat = a_d * dx + (1.0 - a_d) * self._dx_prev
        self._dx_prev = dx_hat

        cutoff = self.min_cutoff + self.beta * abs(dx_hat)
        a = self._alpha(cutoff, dt)
        x_hat = a * x + (1.0 - a) * self._x_prev
        self._x_prev = x_hat
        return x_hat


def _rot_matrix_to_ypr_deg(R: np.ndarray) -> Tuple[float, float, float]:
    """
    Extract (yaw, pitch, roll) in degrees from a relative 3x3 rotation matrix
    in MediaPipe OpenGL camera space (+X right, +Y up, +Z toward viewer).
    """
    sy = max(-1.0, min(1.0, float(R[1, 2])))
    pitch = math.degrees(math.asin(sy))
    yaw = math.degrees(math.atan2(float(R[0, 2]), float(R[2, 2])))
    roll = math.degrees(math.atan2(float(R[1, 0]), float(R[1, 1])))
    return yaw, pitch, roll


class WebcamXYZTracker(QObject):
    status_changed = Signal(bool, str)  # (face_detected, status_text)
    pose_updated = Signal(float, float, float, float, float, float)  # (x, y, z, yaw, pitch, roll)
    frame_ready = Signal(QImage)
    log_message = Signal(str)

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._enabled = False
        self._cam_index = 0
        self._sensitivity = 1.0
        self._restart_cam = False

        # Neutral 3D reference (3x3 rotation matrix + 3D translation in cm)
        self._has_ref = False
        self._ref_R = np.eye(3, dtype=np.float64)
        self._ref_t = np.zeros(3, dtype=np.float64)
        self._raw_R = np.eye(3, dtype=np.float64)
        self._raw_t = np.zeros(3, dtype=np.float64)

        # 3-sample median glitch rejector (eliminates single-frame blink/edge spikes!)
        self._med_bufs: List[Deque[float]] = [collections.deque(maxlen=3) for _ in range(6)]
        self._last_good_raw: Optional[Tuple[float, float, float, float, float, float]] = None

        # Gentle One-Euro pre-filters (main TrackIR smoothness comes from 120Hz AccelaPacer)
        self._f_x = OneEuroFilter(min_cutoff=1.8, beta=0.14)
        self._f_y = OneEuroFilter(min_cutoff=1.8, beta=0.14)
        self._f_z = OneEuroFilter(min_cutoff=1.3, beta=0.10)
        self._f_yaw = OneEuroFilter(min_cutoff=2.0, beta=0.08)
        self._f_pitch = OneEuroFilter(min_cutoff=1.8, beta=0.08)
        self._f_roll = OneEuroFilter(min_cutoff=1.6, beta=0.07)

        # Filtered output
        self._x = 0.0
        self._y = 0.0
        self._z = 0.0
        self._yaw = 0.0
        self._pitch = 0.0
        self._roll = 0.0
        self._face_detected = False
        self._last_status = (False, "")

    def _reset_filters(self):
        for f in (self._f_x, self._f_y, self._f_z, self._f_yaw, self._f_pitch, self._f_roll):
            f.reset(0.0)
        for b in self._med_bufs:
            b.clear()
        self._last_good_raw = None

    def configure(self, enabled: bool, cam_index: int, sensitivity: float):
        with self._lock:
            cam_changed = (cam_index != self._cam_index) or (enabled != self._enabled)
            self._enabled = enabled
            self._cam_index = cam_index
            self._sensitivity = max(0.2, min(3.0, float(sensitivity)))
            if cam_changed:
                self._restart_cam = True
            if not enabled:
                self._x = self._y = self._z = 0.0
                self._yaw = self._pitch = self._roll = 0.0
                self._face_detected = False
                self._reset_filters()
        if not enabled:
            self.pose_updated.emit(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    def recenter(self):
        with self._lock:
            # Capture fresh reference from the very next detected frame so X, Y, Z and Y, P, R
            # re-zero cleanly to the exact current head position
            self._has_ref = False
            self._x = self._y = self._z = 0.0
            self._yaw = self._pitch = self._roll = 0.0
            self._reset_filters()
        self.pose_updated.emit(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    def get_xyz(self) -> Tuple[float, float, float]:
        with self._lock:
            if not self._enabled:
                return (0.0, 0.0, 0.0)
            return (self._x, self._y, self._z)

    def get_full_state(self) -> Tuple[bool, float, float, float, float, float, float]:
        """Returns (face_detected, x, y, z, yaw, pitch, roll)."""
        with self._lock:
            if not self._enabled:
                return (False, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
            return (self._face_detected, self._x, self._y, self._z, self._yaw, self._pitch, self._roll)

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _emit_status(self, detected: bool, text: str):
        if (detected, text) != self._last_status:
            self._last_status = (detected, text)
            self.status_changed.emit(detected, text)

    def _run(self):
        model_path = _resolve_model_path()
        if not model_path:
            self.log_message.emit(f"MediaPipe 얼굴 모델 없음: {MODEL_FILENAME}")
            self._emit_status(False, "모델 파일 없음")
            return

        try:
            options = mp_vision.FaceLandmarkerOptions(
                base_options=mp_python.BaseOptions(model_asset_path=model_path),
                running_mode=mp_vision.RunningMode.VIDEO,
                num_faces=1,
                min_face_detection_confidence=0.5,
                min_face_presence_confidence=0.5,
                min_tracking_confidence=0.5,
                output_facial_transformation_matrixes=True,
            )
            landmarker = mp_vision.FaceLandmarker.create_from_options(options)
        except Exception as e:
            self.log_message.emit(f"MediaPipe FaceLandmarker 로드 실패: {e}")
            self._emit_status(False, "모델 로드 실패")
            return

        cap: Optional[cv2.VideoCapture] = None
        last_detect_time = 0.0
        last_preview_time = 0.0
        last_ts_ms = 0

        try:
            while not self._stop_event.is_set():
                with self._lock:
                    enabled = self._enabled
                    cam_index = self._cam_index
                    sensitivity = self._sensitivity
                    need_restart = self._restart_cam
                    self._restart_cam = False

                if not enabled:
                    if cap is not None:
                        cap.release()
                        cap = None
                        self.log_message.emit("웹캠 6DoF 비활성화됨")
                        self.frame_ready.emit(QImage())
                    self._emit_status(False, "OFF")
                    time.sleep(0.15)
                    continue

                if need_restart and cap is not None:
                    cap.release()
                    cap = None

                if cap is None:
                    self._emit_status(False, f"카메라 {cam_index} 여는 중...")
                    cap = _open_camera(cam_index)
                    if cap is None:
                        self._emit_status(False, f"카메라 {cam_index} 열기 실패")
                        self.log_message.emit(f"웹캠 {cam_index} 열기 실패 (연결/권한 확인)")
                        time.sleep(2.0)
                        continue
                    self.log_message.emit(f"웹캠 {cam_index} 연결됨 (MediaPipe 478점 3D 6DoF 활성화)")
                    self._emit_status(False, f"카메라 {cam_index} 얼굴 대기 중")

                ok, frame = cap.read()
                if not ok or frame is None:
                    time.sleep(0.01)
                    continue

                h, w = frame.shape[:2]
                if w != 320:
                    nh = max(120, int(round(h * (320.0 / w))))
                    small = cv2.resize(frame, (320, nh), interpolation=cv2.INTER_LINEAR)
                else:
                    small = frame

                sh, sw = small.shape[:2]
                rgb = cv2.cvtColor(small, cv2.COLOR_BGR2RGB)
                mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)

                now = time.monotonic()
                ts_ms = int(now * 1000.0)
                if ts_ms <= last_ts_ms:
                    ts_ms = last_ts_ms + 1
                last_ts_ms = ts_ms

                result = landmarker.detect_for_video(mp_img, ts_ms)

                landmarks = None
                if result.face_landmarks and result.facial_transformation_matrixes:
                    landmarks = result.face_landmarks[0]
                    M = np.asarray(result.facial_transformation_matrixes[0], dtype=np.float64)
                    R_cur = M[:3, :3]
                    t_cur = M[:3, 3]  # centimeters in camera frame

                    # Reject corrupted / non-orthonormal transformation matrices
                    det_r = float(np.linalg.det(R_cur))
                    if abs(det_r - 1.0) > 0.12:
                        continue

                    with self._lock:
                        self._raw_R = R_cur.copy()
                        self._raw_t = t_cur.copy()
                        if not self._has_ref:
                            self._ref_R = R_cur.copy()
                            self._ref_t = t_cur.copy()
                            self._has_ref = True

                        # Relative 3D rotation via matrix inverse -> zero cross-axis coupling!
                        R_rel = self._ref_R.T @ R_cur
                        raw_yaw, raw_pitch, raw_roll = _rot_matrix_to_ypr_deg(R_rel)

                        # Relative 3D translation in cm (mirrored X so leaning right = +X)
                        dt = t_cur - self._ref_t
                        tx = max(-25.0, min(25.0, -float(dt[0]) * sensitivity))
                        ty = max(-20.0, min(20.0,  float(dt[1]) * sensitivity))
                        tz = max(-25.0, min(25.0,  float(dt[2]) * sensitivity))

                        # Ergonomic upward pitch boost (looking up is physically tighter on webcams)
                        pitch_boost = 1.55 if raw_pitch > 0.0 else 1.0
                        tyaw = max(-80.0, min(80.0, raw_yaw * sensitivity))
                        tpitch = max(-60.0, min(75.0, raw_pitch * pitch_boost * sensitivity))
                        troll = max(-50.0, min(50.0, raw_roll * sensitivity))

                        raw_vec = (tx, ty, tz, tyaw, tpitch, troll)

                        # Spike slew-rate rejector: ignore impossible single-frame blink/edge jumps
                        if self._last_good_raw is not None:
                            max_jump = (12.0, 12.0, 14.0, 32.0, 28.0, 26.0)
                            if any(abs(raw_vec[i] - self._last_good_raw[i]) > max_jump[i] for i in range(6)):
                                raw_vec = self._last_good_raw
                        self._last_good_raw = raw_vec

                        # 3-sample median filter completely destroys 1-frame glitches
                        med_vals = []
                        for i in range(6):
                            self._med_bufs[i].append(raw_vec[i])
                            s = sorted(self._med_bufs[i])
                            med_vals.append(s[len(s) // 2])

                        # One-Euro pre-filtering
                        self._x = self._f_x.filter(med_vals[0], now)
                        self._y = self._f_y.filter(med_vals[1], now)
                        self._z = self._f_z.filter(med_vals[2], now)
                        self._yaw = self._f_yaw.filter(med_vals[3], now)
                        self._pitch = self._f_pitch.filter(med_vals[4], now)
                        self._roll = self._f_roll.filter(med_vals[5], now)
                        self._face_detected = True
                        out_pose = (self._x, self._y, self._z, self._yaw, self._pitch, self._roll)

                    self.pose_updated.emit(*out_pose)
                    last_detect_time = now
                    self._emit_status(True, f"카메라 {cam_index} 478점 추적 중")
                else:
                    if now - last_detect_time > 0.6:
                        with self._lock:
                            self._face_detected = False
                        self._emit_status(False, f"카메라 {cam_index} 얼굴 미인식 (유지)")

                # Emit mirrored annotated preview frame (~15 fps)
                if now - last_preview_time >= 0.066:
                    last_preview_time = now
                    vis = rgb.copy()
                    if landmarks is not None:
                        xs = [int(lm.x * sw) for lm in landmarks]
                        ys = [int(lm.y * sh) for lm in landmarks]
                        cv2.rectangle(
                            vis,
                            (max(0, min(xs)), max(0, min(ys))),
                            (min(sw - 1, max(xs)), min(sh - 1, max(ys))),
                            (34, 197, 94),
                            1,
                        )
                        for idx in PREVIEW_LANDMARKS:
                            if idx < len(landmarks):
                                px = int(landmarks[idx].x * sw)
                                py = int(landmarks[idx].y * sh)
                                col = (250, 204, 21) if idx == 1 else (56, 189, 248)
                                cv2.circle(vis, (px, py), 2, col, -1)

                    vis = cv2.flip(vis, 1)
                    qimg = QImage(
                        vis.data,
                        vis.shape[1],
                        vis.shape[0],
                        vis.strides[0],
                        QImage.Format_RGB888,
                    ).copy()
                    self.frame_ready.emit(qimg)
        finally:
            landmarker.close()
            if cap is not None:
                cap.release()
