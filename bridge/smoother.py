"""TrackIR-like Accela nonlinear smoothing + 120Hz smooth output pacer."""

import math
import threading
import time
from typing import Callable, Optional, Tuple


def _accela_step(cur: float, target: float, dt: float, smooth_level: float, deadzone: float, scale: float) -> float:
    """
    OpenTrack Accela-inspired nonlinear smoother:
      - Inside deadzone: zero movement (rock-solid for reading cockpit gauges/MFDs)
      - Small motion: heavy silky smoothing (eliminates webcam/IMU micro-jitter)
      - Fast head turn: nonlinear acceleration catches up cleanly with minimal lag
    """
    if smooth_level <= 0.05:
        return target

    err = target - cur
    abs_err = abs(err)
    if abs_err <= deadzone:
        return cur

    eff = abs_err - deadzone
    # Normalized error relative to axis scale (deg for rotation, cm for translation)
    norm = eff / max(scale, 0.1)

    # Higher smooth_level -> slower glide on micro-movements, still fast on big turns
    # smooth_level = 5.0 is the TrackIR 5 balanced sweet spot
    gain = 26.0 / (0.65 + 0.55 * smooth_level)
    rate = gain * (norm ** 1.55) * scale + (3.2 / (0.5 + 0.45 * smooth_level)) * eff

    max_step = rate * dt
    if max_step >= abs_err:
        return target
    return cur + math.copysign(max_step, err)


class AccelaPacer:
    """
    Runs a dedicated 120 Hz output loop that smoothly paces & filters the latest
    target 6DoF pose (from 30Hz webcam or 100Hz XIAO) into TrackIR/FreeTrack & UDP.
    """

    def __init__(self, on_output: Optional[Callable[[float, float, float, float, float, float], None]] = None):
        self._lock = threading.Lock()
        self._on_output = on_output
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._smoothing = 5.0     # 0.0 (off) .. 10.0 (maximum silky smoothness)
        self._deadzone_deg = 0.30 # 0.0 .. 2.0 degrees

        self._active = False
        self._target = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]   # x, y, z, yaw, pitch, roll
        self._current = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]

    def set_params(self, smoothing: float, deadzone_deg: float):
        with self._lock:
            self._smoothing = max(0.0, min(10.0, float(smoothing)))
            self._deadzone_deg = max(0.0, min(2.0, float(deadzone_deg)))

    def set_target(self, x: float, y: float, z: float, yaw: float, pitch: float, roll: float):
        with self._lock:
            self._target = [x, y, z, yaw, pitch, roll]
            self._active = True

    def snap_to_zero(self):
        with self._lock:
            self._target = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            self._current = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        if self._on_output is not None:
            self._on_output(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    def get_current(self) -> Tuple[float, float, float, float, float, float]:
        with self._lock:
            return tuple(self._current)

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _run(self):
        target_dt = 1.0 / 120.0
        last_t = time.perf_counter()

        while not self._stop_event.is_set():
            now = time.perf_counter()
            dt = min(0.05, max(0.001, now - last_t))
            last_t = now

            out_pose = None
            with self._lock:
                if self._active:
                    sm = self._smoothing
                    dz_rot = self._deadzone_deg
                    dz_pos = dz_rot * 0.30  # cm deadzone proportional to deg deadzone (2/3 of 0.45)

                    # X, Y, Z (cm)
                    for i in range(3):
                        self._current[i] = _accela_step(
                            self._current[i], self._target[i], dt, sm, dz_pos, scale=1.5
                        )
                    # Yaw, Pitch, Roll (deg)
                    for i in range(3, 6):
                        self._current[i] = _accela_step(
                            self._current[i], self._target[i], dt, sm, dz_rot, scale=2.5
                        )
                    out_pose = tuple(self._current)

            if out_pose is not None and self._on_output is not None:
                self._on_output(*out_pose)

            elapsed = time.perf_counter() - now
            rem = target_dt - elapsed
            if rem > 0.0005:
                time.sleep(rem)
