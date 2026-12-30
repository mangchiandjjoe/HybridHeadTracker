"""Direct FreeTrack 2.0 / TrackIR (NPClient64.dll) output for DCS, IL-2, MSFS 2020/2024, X-Plane."""

import ctypes
import math
import mmap
import os
import shutil
import sys
import threading
import winreg
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

FREETRACK_SHM_NAME = "FT_SharedMem"
DLL_FILES = (
    "NPClient64.dll",
    "NPClient.dll",
    "freetrackclient64.dll",
    "freetrackclient.dll",
    "TrackIR.exe",
    "facetracknoir supported games.csv",
)


class FTData(ctypes.Structure):
    _fields_ = [
        ("DataID", ctypes.c_uint32),
        ("CamWidth", ctypes.c_int32),
        ("CamHeight", ctypes.c_int32),
        ("Yaw", ctypes.c_float),
        ("Pitch", ctypes.c_float),
        ("Roll", ctypes.c_float),
        ("X", ctypes.c_float),
        ("Y", ctypes.c_float),
        ("Z", ctypes.c_float),
        ("RawYaw", ctypes.c_float),
        ("RawPitch", ctypes.c_float),
        ("RawRoll", ctypes.c_float),
        ("RawX", ctypes.c_float),
        ("RawY", ctypes.c_float),
        ("RawZ", ctypes.c_float),
        ("X1", ctypes.c_float),
        ("Y1", ctypes.c_float),
        ("X2", ctypes.c_float),
        ("Y2", ctypes.c_float),
        ("X3", ctypes.c_float),
        ("Y3", ctypes.c_float),
        ("X4", ctypes.c_float),
        ("Y4", ctypes.c_float),
    ]


class FTHeap(ctypes.Structure):
    _fields_ = [
        ("data", FTData),
        ("GameID", ctypes.c_int32),
        ("table", ctypes.c_ubyte * 8),
        ("GameID2", ctypes.c_int32),
    ]


def _get_source_freetrack_dir() -> Optional[Path]:
    candidates = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "freetrack")
    candidates.append(Path(__file__).resolve().parent / "freetrack")
    for c in candidates:
        if c.exists() and (c / "NPClient64.dll").exists():
            return c
    return None


def _get_install_freetrack_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = Path(appdata) / "HybridHeadTracker" / "freetrack"
    else:
        base = Path.home() / ".hybrid_headtracker" / "freetrack"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _load_game_table(csv_path: Path) -> Dict[int, Tuple[str, bytes]]:
    """Parse opentrack's 'facetracknoir supported games.csv' identically to opentrack csv.cpp."""
    games: Dict[int, Tuple[str, bytes]] = {}
    if not csv_path.exists():
        return games
    try:
        with csv_path.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                parts = line.rstrip("\r\n").split(";")
                if len(parts) != 8:
                    continue
                try:
                    game_id = int(parts[6].strip())
                except ValueError:
                    continue
                name = parts[1].strip()
                proto = parts[3].strip()
                ftn_id = parts[7].strip()

                table = b"\x00" * 8
                if proto != "V160" and len(ftn_id) == 22:
                    try:
                        raw11 = bytes.fromhex(ftn_id)
                        # Exact opentrack do_scanf byte order:
                        # tmp[0..3] = raw11[5,4,3,2], tmp[4..7] = raw11[9,8,7,6]
                        table = bytes([
                            raw11[5], raw11[4], raw11[3], raw11[2],
                            raw11[9], raw11[8], raw11[7], raw11[6],
                        ])
                    except ValueError:
                        pass
                games[game_id] = (name, table)
    except OSError:
        pass
    return games


class FreeTrackOutput:
    """Writes 6DoF poses directly to Windows FT_SharedMem for TrackIR / FreeTrack games."""

    def __init__(
        self,
        on_log: Optional[Callable[[str], None]] = None,
        on_game_changed: Optional[Callable[[str], None]] = None,
    ):
        self._lock = threading.Lock()
        self._on_log = on_log
        self._on_game_changed = on_game_changed
        self._shm: Optional[mmap.mmap] = None
        self._heap: Optional[FTHeap] = None
        self._games: Dict[int, Tuple[str, bytes]] = {}
        self._active = False
        self._last_game_id = 0
        self._connected_game = ""

    def _log(self, msg: str):
        if self._on_log:
            self._on_log(msg)

    def start(self) -> bool:
        with self._lock:
            if self._active:
                return True

            src_dir = _get_source_freetrack_dir()
            dst_dir = _get_install_freetrack_dir()

            if src_dir is not None:
                for fname in DLL_FILES:
                    src = src_dir / fname
                    dst = dst_dir / fname
                    if src.exists():
                        try:
                            if not dst.exists() or dst.stat().st_size != src.stat().st_size:
                                shutil.copy2(src, dst)
                        except OSError:
                            pass

            if not (dst_dir / "NPClient64.dll").exists():
                self._log("NPClient64.dll을 찾을 수 없어 게임 직접 연결을 시작할 수 없습니다.")
                return False

            # Register HKCU TrackIR & FreeTrack DLL paths (no admin required)
            path_str = str(dst_dir) + "\\"
            try:
                with winreg.CreateKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\NaturalPoint\NATURALPOINT\NPClient Location",
                ) as k:
                    winreg.SetValueEx(k, "Path", 0, winreg.REG_SZ, path_str)
                with winreg.CreateKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Freetrack\FreetrackClient",
                ) as k:
                    winreg.SetValueEx(k, "Path", 0, winreg.REG_SZ, path_str)
            except OSError as e:
                self._log(f"TrackIR 레지스트리 등록 실패: {e}")
                return False

            self._games = _load_game_table(dst_dir / "facetracknoir supported games.csv")

            try:
                self._shm = mmap.mmap(-1, ctypes.sizeof(FTHeap), tagname=FREETRACK_SHM_NAME)
                self._heap = FTHeap.from_buffer(self._shm)
                self._heap.data.CamWidth = 640
                self._heap.data.CamHeight = 480
                self._last_game_id = 0
                self._active = True
                self._log(
                    f"게임 직접 연결 활성화됨 (TrackIR / FreeTrack, {len(self._games)}개 게임 지원)"
                )
                return True
            except OSError as e:
                self._log(f"FT_SharedMem 생성 실패: {e}")
                self._cleanup_shm()
                return False

    def _cleanup_shm(self):
        self._heap = None
        if self._shm is not None:
            try:
                self._shm.close()
            except OSError:
                pass
            self._shm = None
        self._active = False

    def stop(self):
        with self._lock:
            self._cleanup_shm()

    def is_game_connected(self) -> bool:
        with self._lock:
            return bool(self._active and self._last_game_id != 0)

    def reset_game_connection(self):
        """Clear GameID handshake when the detected game process has exited."""
        with self._lock:
            self._last_game_id = 0
            self._connected_game = ""
            if self._active and self._heap is not None:
                self._heap.GameID = 0
                self._heap.GameID2 = 0
                for i in range(8):
                    self._heap.table[i] = 0

    def send(
        self,
        x_cm: float,
        y_cm: float,
        z_cm: float,
        yaw_deg: float,
        pitch_deg: float,
        roll_deg: float,
    ):
        with self._lock:
            if not self._active or self._heap is None:
                return

            d2r = math.pi / 180.0
            # Match opentrack proto-ft units & sign conventions:
            #   X, Y, Z in millimeters (cm * 10)
            #   Yaw, Pitch, Roll in radians (with BMS 90-deg guard)
            if abs(pitch_deg - 90.0) < 0.15:
                pitch_deg = 89.86

            data = self._heap.data
            data.X = float(x_cm * 10.0)
            data.Y = float(y_cm * 10.0)
            data.Z = float(z_cm * 10.0)
            data.Yaw = float(-yaw_deg * d2r)
            data.Pitch = float(-pitch_deg * d2r)
            data.Roll = float(roll_deg * d2r)

            data.RawX = data.X
            data.RawY = data.Y
            data.RawZ = data.Z
            data.RawYaw = data.Yaw
            data.RawPitch = float(pitch_deg * d2r)
            data.RawRoll = data.Roll

            # Handle TrackIR GameID -> 8-byte encryption table handshake
            gid = int(self._heap.GameID)
            if gid != self._last_game_id:
                name, table = self._games.get(gid, (f"Game #{gid}", b"\x00" * 8))
                for i in range(8):
                    self._heap.table[i] = table[i]
                self._heap.GameID2 = gid
                data.DataID = 0
                self._last_game_id = gid
                if gid != 0:
                    self._connected_game = name
                    self._log(f"게임 연결 감지됨: {name} (ID {gid})")
                    if self._on_game_changed:
                        self._on_game_changed(name)
            else:
                data.DataID = (int(data.DataID) + 1) & 0xFFFFFFFF
