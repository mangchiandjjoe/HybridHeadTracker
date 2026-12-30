"""Windows System Tray & Monitor GUI for XIAO nRF52840 Sense Head Tracker."""

import base64
import ctypes
import os
import subprocess
import sys
import threading
import time
import winreg
from datetime import datetime
from typing import Dict, Optional

from PySide6.QtCore import QByteArray, QFileInfo, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QCloseEvent, QImage, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileIconProvider,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QSystemTrayIcon,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from backend import TrackerWorker, estimate_battery_percent, list_serial_ports
from config_store import AppConfig, load_config, save_config
from curves import CurveMapper, CurvesTabWidget
from freetrack_output import FreeTrackOutput
from head_widget import Head3DWidget
from hotkeys import GlobalHotkeyListener, format_binding
from i18n import LANGUAGES, set_language, tr
from icons import LedIndicator, make_status_icon
from smoother import AccelaPacer
from webcam_tracker import WebcamXYZTracker, probe_cameras


# Known flight simulator executable names -> friendly app profile names
KNOWN_SIM_EXES = {
    "dcs.exe": "DCS",
    "il-2.exe": "IL-2",
    "flightsimulator2024.exe": "FS2024",
    "flightsimulator.exe": "MSFS 2020",
    "x-plane.exe": "X-Plane",
    "aces.exe": "War Thunder",
    "falcon bms.exe": "Falcon BMS",
    "bms.exe": "Falcon BMS",
    "condor.exe": "Condor",
    "prepar3d.exe": "Prepar3D",
    "fsx.exe": "FSX",
}

TH32CS_SNAPPROCESS = 0x00000002


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", ctypes.c_uint32),
        ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _get_running_processes() -> Dict[str, int]:
    """Fast native Win32 process snapshot returning {exe_name_lower: pid}."""
    procs: Dict[str, int] = {}
    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == ctypes.c_void_p(-1).value or snap == -1:
        return procs
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if k32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                if pe.szExeFile:
                    procs[pe.szExeFile.lower()] = int(pe.th32ProcessID)
                if not k32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        k32.CloseHandle(snap)
    return procs


def _get_exe_path_from_pid(pid: int) -> Optional[str]:
    if not pid:
        return None
    k32 = ctypes.windll.kernel32
    hproc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not hproc:
        return None
    try:
        size = ctypes.c_uint32(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if k32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
            return buf.value
    finally:
        k32.CloseHandle(hproc)
    return None


def _get_exe_path_from_hwnd(hwnd: int) -> Optional[str]:
    if not hwnd:
        return None
    pid = ctypes.c_uint32(0)
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return _get_exe_path_from_pid(int(pid.value))


RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_NAME = "HybridHeadTracker"
LEGACY_RUN_REG_NAME = "XIAOHeadTracker"


def _get_startup_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{os.path.abspath(sys.executable)}"'
    return f'"{os.path.abspath(sys.executable)}" "{os.path.abspath(__file__)}"'


def is_windows_startup_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, RUN_REG_NAME)
            return bool(str(val).strip())
    except OSError:
        return False


def set_windows_startup(enabled: bool) -> bool:
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH) as k:
            # Clean up legacy startup entry if present
            try:
                winreg.DeleteValue(k, LEGACY_RUN_REG_NAME)
            except FileNotFoundError:
                pass
            if enabled:
                winreg.SetValueEx(k, RUN_REG_NAME, 0, winreg.REG_SZ, _get_startup_command())
            else:
                try:
                    winreg.DeleteValue(k, RUN_REG_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


class MainWindow(QMainWindow):
    game_detected_signal = Signal(str)
    cameras_probed_signal = Signal(list)

    def __init__(self):
        super().__init__()
        self.cfg: AppConfig = load_config()
        set_language(self.cfg.language)
        self._quitting = False
        self._current_icon_state = "disconnected"
        self._current_status_text = tr("state_init")
        self._last_auto_game = ""
        self._last_game_exe_path: Optional[str] = None
        self._game_icon_pixmap: Optional[QPixmap] = None
        self._icon_provider = QFileIconProvider()
        self._freetrack_game = ""
        self._last_telemetry_ts = 0.0
        self._last_game_led = ("", "", "")

        self.game_detected_signal.connect(self._on_freetrack_game_detected)
        self.cameras_probed_signal.connect(self._on_startup_cameras_probed)

        self.setWindowTitle("HybridHeadTracker")
        self.setMinimumSize(880, 560)

        # Pre-generate status icons
        self._icons = {
            "disconnected": make_status_icon("disconnected"),
            "connecting": make_status_icon("connecting"),
            "usb": make_status_icon("usb"),
            "ble": make_status_icon("ble"),
        }
        self.setWindowIcon(self._icons["disconnected"])

        # 6DoF response curve mapper (persisted in config.json)
        self.curve_mapper = CurveMapper(self.cfg.curves, invert_rear_lr=self.cfg.invert_rear_lr)

        # Global keyboard / joystick recenter hotkey listener (SDL2 DirectInput/XInput + Win32)
        self.hotkeys = GlobalHotkeyListener()
        self.hotkeys.set_binding(self.cfg.recenter_binding)
        self.hotkeys.recenter_triggered.connect(self._on_hotkey_recenter)
        self.hotkeys.captured.connect(self._on_hotkey_captured)
        self.hotkeys.capture_timeout.connect(self._on_hotkey_capture_timeout)
        self.hotkeys.log_message.connect(self._append_log)

        # Webcam X/Y/Z + optional Y/P/R tracker
        self.webcam = WebcamXYZTracker()
        self.webcam.status_changed.connect(self._on_webcam_status)
        self.webcam.pose_updated.connect(self._on_webcam_pose)
        self.webcam.frame_ready.connect(self._on_webcam_frame)
        self.webcam.log_message.connect(self._append_log)

        # Direct FreeTrack / TrackIR shared memory output (DCS, IL-2, FS2024, X-Plane)
        self.freetrack_out = FreeTrackOutput(
            on_log=self._log_from_worker,
            on_game_changed=lambda name: self.game_detected_signal.emit(name),
        )

        # 120Hz TrackIR-like Accela smoother & output pacer
        self.pacer = AccelaPacer()
        self.pacer.set_params(self.cfg.smooth_level, self.cfg.deadzone_deg)

        # Worker thread (merges XIAO Yaw/Pitch/Roll with Webcam X/Y/Z & optional Yaw drift fix)
        self.worker = TrackerWorker(
            cam_state_provider=self.webcam.get_full_state,
            curve_mapper=self.curve_mapper,
            freetrack_out=self.freetrack_out,
            pacer=self.pacer,
        )
        self.pacer._on_output = self.worker.send_udp_pose
        self.worker.state_changed.connect(self._on_state_changed)
        self.worker.telemetry.connect(self._on_telemetry)
        self.worker.log_message.connect(self._append_log)
        self.worker.ble_scan_finished.connect(self._on_ble_scan_finished)
        self.worker.button_recentered.connect(self._on_device_recentered)

        self._build_ui()
        self._build_tray()
        self._load_config_into_ui()
        self._restore_window_layout()

        # Apply initial settings and start workers (webcam starts right after startup camera scan)
        self._push_settings_to_worker(trigger_reconnect=False)
        self.pacer.start()
        self.hotkeys.start()
        self.worker.start()

        # Smooth 30Hz UI preview timer reading from the 120Hz Accela pacer
        self._preview_timer = QTimer(self)
        self._preview_timer.timeout.connect(self._update_smooth_preview)
        self._preview_timer.start(33)

        # Lightweight 2s running-app & foreground-window poll for per-app curve auto-switching
        self._game_poll_timer = QTimer(self)
        self._game_poll_timer.timeout.connect(self._poll_running_app)
        self._game_poll_timer.start(2000)

        # 500ms LED status updater (gray = no app, red = app running/disconnected, green = streaming)
        self._led_timer = QTimer(self)
        self._led_timer.timeout.connect(self._update_game_led)
        self._led_timer.start(500)
        self._update_game_led()

        # Auto-scan webcams on startup in background (before opening camera) and select first webcam
        threading.Thread(target=self._startup_scan_cameras, daemon=True).start()

    # ---------------- UI Construction ----------------
    def _build_ui(self):
        root = QWidget()
        main_layout = QHBoxLayout(root)
        main_layout.setSpacing(12)

        left_col = QVBoxLayout()
        left_col.setSpacing(10)
        right_col = QVBoxLayout()
        right_col.setSpacing(10)

        # 1. Status & Live 3D Head Monitor (Left Top)
        self.status_group = QGroupBox(tr("grp_monitor"))
        status_layout = QVBoxLayout(self.status_group)
        status_layout.setContentsMargins(8, 8, 8, 8)
        status_layout.setSpacing(6)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        self.lbl_state = QLabel(f"● {tr('state_waiting')}")
        self.lbl_state.setStyleSheet("font-size: 14px; font-weight: bold;")
        self.lbl_state.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.lbl_battery = QLabel(tr("lbl_battery_na"))
        self.lbl_battery.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.lbl_battery.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)
        header_row.addWidget(self.lbl_state, 1)
        header_row.addWidget(self.lbl_battery)

        # Game / App connection LED status bar + executable icon
        game_led_row = QHBoxLayout()
        game_led_row.setContentsMargins(0, 0, 0, 0)
        game_led_row.setSpacing(6)
        self.led_game_main = LedIndicator(diameter=14)
        self.lbl_game_icon_main = QLabel()
        self.lbl_game_icon_main.setFixedSize(18, 18)
        self.lbl_game_icon_main.setScaledContents(True)
        self.lbl_game_icon_main.hide()
        self.lbl_game_status = QLabel(tr("game_none"))
        self.lbl_game_status.setStyleSheet("color: #94A3B8; font-weight: bold;")
        game_led_row.addWidget(self.led_game_main)
        game_led_row.addWidget(self.lbl_game_icon_main)
        game_led_row.addWidget(self.lbl_game_status, 1)

        self.head_view = Head3DWidget()
        self.head_view.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        self.btn_recenter = QPushButton(tr("btn_recenter"))
        self.btn_calibrate = QPushButton(tr("btn_calibrate"))
        self.btn_reconnect = QPushButton(tr("btn_reconnect"))
        self.btn_recenter.clicked.connect(self._recenter_all)
        self.btn_calibrate.clicked.connect(lambda: self.worker.send_command("c"))
        self.btn_reconnect.clicked.connect(self._on_reconnect_clicked)
        btn_row.addWidget(self.btn_recenter)
        btn_row.addWidget(self.btn_calibrate)
        btn_row.addWidget(self.btn_reconnect)

        status_layout.addLayout(header_row, 0)
        status_layout.addLayout(game_led_row, 0)
        status_layout.addWidget(self.head_view, 1)
        status_layout.addLayout(btn_row, 0)

        left_col.addWidget(self.status_group, 1)

        # 2. Connection & Device Selection (Left Bottom)
        self.conn_group = QGroupBox(tr("grp_conn"))
        self.conn_form = QFormLayout(self.conn_group)

        self.lbl_conn_mode = QLabel(tr("lbl_conn_mode"))
        self.cmb_mode = QComboBox()
        self.cmb_mode.addItem(tr("mode_auto"), "auto")
        self.cmb_mode.addItem(tr("mode_usb"), "usb")
        self.cmb_mode.addItem(tr("mode_ble"), "ble")
        self.cmb_mode.currentIndexChanged.connect(self._on_settings_changed)
        self.conn_form.addRow(self.lbl_conn_mode, self.cmb_mode)

        self.lbl_rot_source = QLabel(tr("lbl_rot_source"))
        self.cmb_rot_source = QComboBox()
        self.cmb_rot_source.addItem(tr("rot_device"), "device")
        self.cmb_rot_source.addItem(tr("rot_webcam"), "webcam")
        self.cmb_rot_source.currentIndexChanged.connect(self._on_rotation_source_changed)
        self.conn_form.addRow(self.lbl_rot_source, self.cmb_rot_source)

        # Saved BLE device display + scan/select controls
        self.lbl_saved_ble_title = QLabel(tr("lbl_saved_ble"))
        self.lbl_saved_ble = QLabel(tr("ble_default"))
        self.lbl_saved_ble.setWordWrap(True)
        self.conn_form.addRow(self.lbl_saved_ble_title, self.lbl_saved_ble)

        self.lbl_ble_select_title = QLabel(tr("lbl_ble_select"))
        ble_scan_row = QHBoxLayout()
        self.cmb_ble_devices = QComboBox()
        self.cmb_ble_devices.setPlaceholderText(tr("ble_placeholder"))
        self.btn_scan_ble = QPushButton(tr("btn_scan_ble"))
        self.btn_save_ble = QPushButton(tr("btn_save_ble"))
        self.btn_scan_ble.clicked.connect(self._on_scan_ble)
        self.btn_save_ble.clicked.connect(self._on_save_selected_ble)
        ble_scan_row.addWidget(self.cmb_ble_devices, 1)
        ble_scan_row.addWidget(self.btn_scan_ble)
        ble_scan_row.addWidget(self.btn_save_ble)
        self.conn_form.addRow(self.lbl_ble_select_title, ble_scan_row)

        # USB port selection
        self.lbl_usb_port_title = QLabel(tr("lbl_usb_port"))
        usb_row = QHBoxLayout()
        self.cmb_usb_port = QComboBox()
        self.btn_refresh_usb = QPushButton(tr("btn_refresh"))
        self.btn_refresh_usb.clicked.connect(self._refresh_usb_ports)
        self.cmb_usb_port.currentIndexChanged.connect(self._on_settings_changed)
        usb_row.addWidget(self.cmb_usb_port, 1)
        usb_row.addWidget(self.btn_refresh_usb)
        self.conn_form.addRow(self.lbl_usb_port_title, usb_row)

        # Output protocol (Direct TrackIR/FreeTrack vs OpenTrack UDP)
        self.lbl_output_mode_title = QLabel(tr("lbl_output_mode"))
        self.cmb_output_mode = QComboBox()
        self.cmb_output_mode.addItem(tr("out_both"), "both")
        self.cmb_output_mode.addItem(tr("out_freetrack"), "freetrack")
        self.cmb_output_mode.addItem(tr("out_udp"), "udp")
        self.cmb_output_mode.currentIndexChanged.connect(self._on_output_mode_changed)
        self.conn_form.addRow(self.lbl_output_mode_title, self.cmb_output_mode)

        # OpenTrack UDP target
        self.lbl_udp_title = QLabel(tr("lbl_udp"))
        udp_row = QHBoxLayout()
        self.edt_udp_host = QLineEdit()
        self.spn_udp_port = QSpinBox()
        self.spn_udp_port.setRange(1, 65535)
        self.edt_udp_host.editingFinished.connect(self._on_settings_changed)
        self.spn_udp_port.valueChanged.connect(self._on_settings_changed)
        udp_row.addWidget(self.edt_udp_host, 1)
        udp_row.addWidget(QLabel(":"))
        udp_row.addWidget(self.spn_udp_port)
        self.conn_form.addRow(self.lbl_udp_title, udp_row)

        left_col.addWidget(self.conn_group)

        # 2.5 Webcam 6DoF (X, Y, Z) Hybrid Tracking + Live Video Preview (Right Top)
        self.cam_group = QGroupBox(tr("grp_webcam"))
        cam_outer = QHBoxLayout(self.cam_group)

        cam_form = QFormLayout()
        self.chk_webcam = QCheckBox(tr("chk_webcam"))
        self.chk_webcam.stateChanged.connect(self._on_webcam_settings_changed)
        cam_form.addRow(self.chk_webcam)

        self.chk_yaw_drift_fix = QCheckBox(tr("chk_yaw_fix"))
        self.chk_yaw_drift_fix.stateChanged.connect(self._on_webcam_settings_changed)
        cam_form.addRow(self.chk_yaw_drift_fix)

        self.lbl_webcam_title = QLabel(tr("lbl_webcam"))
        cam_row = QHBoxLayout()
        self.cmb_camera = QComboBox()
        self.btn_refresh_cam = QPushButton(tr("btn_search"))
        self.btn_refresh_cam.clicked.connect(self._refresh_cameras)
        self.cmb_camera.currentIndexChanged.connect(self._on_webcam_settings_changed)
        cam_row.addWidget(self.cmb_camera, 1)
        cam_row.addWidget(self.btn_refresh_cam)
        cam_form.addRow(self.lbl_webcam_title, cam_row)

        self.lbl_sens_title = QLabel(tr("lbl_sens"))
        self.spn_cam_sens = QDoubleSpinBox()
        self.spn_cam_sens.setRange(0.2, 3.0)
        self.spn_cam_sens.setSingleStep(0.1)
        self.spn_cam_sens.setSuffix(" x")
        self.spn_cam_sens.valueChanged.connect(self._on_webcam_settings_changed)
        cam_form.addRow(self.lbl_sens_title, self.spn_cam_sens)

        self.lbl_cam_status_title = QLabel(tr("lbl_status"))
        self.lbl_cam_status = QLabel("OFF")
        self.lbl_cam_status.setWordWrap(True)
        cam_form.addRow(self.lbl_cam_status_title, self.lbl_cam_status)

        self.lbl_cam_preview = QLabel(tr("cam_off"))
        self.lbl_cam_preview.setFixedSize(200, 150)
        self.lbl_cam_preview.setAlignment(Qt.AlignCenter)
        self.lbl_cam_preview.setStyleSheet(
            "background-color: #0F172A; color: #94A3B8; "
            "border: 1px solid #334155; border-radius: 6px;"
        )

        cam_outer.addLayout(cam_form, 1)
        cam_outer.addWidget(self.lbl_cam_preview)

        right_col.addWidget(self.cam_group)

        # 3. Startup & Tray Options (Right Middle)
        self.opt_group = QGroupBox(tr("grp_options"))
        opt_layout = QVBoxLayout(self.opt_group)

        # Language selector (English default)
        lang_row = QHBoxLayout()
        self.lbl_language = QLabel(tr("lbl_language"))
        self.cmb_language = QComboBox()
        for code, name in LANGUAGES:
            self.cmb_language.addItem(name, code)
        self.cmb_language.currentIndexChanged.connect(self._on_language_changed)
        lang_row.addWidget(self.lbl_language)
        lang_row.addWidget(self.cmb_language, 1)
        opt_layout.addLayout(lang_row)

        hotkey_row = QHBoxLayout()
        self.lbl_hotkey_title = QLabel(tr("lbl_hotkey"))
        hotkey_row.addWidget(self.lbl_hotkey_title)
        self.lbl_hotkey = QLabel(tr("hotkey_unset"))
        self.lbl_hotkey.setStyleSheet("font-weight: bold;")
        self.btn_bind_hotkey = QPushButton(tr("btn_bind_hotkey"))
        self.btn_bind_hotkey.clicked.connect(self._on_bind_hotkey)
        self.btn_clear_hotkey = QPushButton(tr("btn_clear"))
        self.btn_clear_hotkey.setMinimumWidth(52)
        self.btn_clear_hotkey.clicked.connect(self._on_clear_hotkey)
        hotkey_row.addWidget(self.lbl_hotkey, 1)
        hotkey_row.addWidget(self.btn_bind_hotkey)
        hotkey_row.addWidget(self.btn_clear_hotkey)
        opt_layout.addLayout(hotkey_row)

        # TrackIR-like Accela smoothing + deadzone tuning
        smooth_row = QHBoxLayout()
        self.lbl_smooth_title = QLabel(tr("lbl_smooth"))
        smooth_row.addWidget(self.lbl_smooth_title)
        self.spn_smooth = QDoubleSpinBox()
        self.spn_smooth.setRange(0.0, 10.0)
        self.spn_smooth.setSingleStep(0.5)
        self.spn_smooth.setDecimals(1)
        self.spn_smooth.valueChanged.connect(self._on_smooth_changed)
        smooth_row.addWidget(self.spn_smooth)

        self.lbl_deadzone_title = QLabel(tr("lbl_deadzone"))
        smooth_row.addWidget(self.lbl_deadzone_title)
        self.spn_deadzone = QDoubleSpinBox()
        self.spn_deadzone.setRange(0.0, 2.0)
        self.spn_deadzone.setSingleStep(0.05)
        self.spn_deadzone.setDecimals(2)
        self.spn_deadzone.setSuffix("°")
        self.spn_deadzone.valueChanged.connect(self._on_smooth_changed)
        smooth_row.addWidget(self.spn_deadzone)
        smooth_row.addStretch(1)
        opt_layout.addLayout(smooth_row)

        self.chk_start_with_windows = QCheckBox(tr("chk_win_startup"))
        self.chk_start_in_tray = QCheckBox(tr("chk_start_tray"))
        self.chk_minimize_to_tray = QCheckBox(tr("chk_min_tray"))
        self.chk_invert_rear_lr = QCheckBox(tr("chk_invert_rear"))
        self.chk_start_with_windows.stateChanged.connect(self._on_windows_startup_changed)
        self.chk_start_in_tray.stateChanged.connect(self._on_settings_changed)
        self.chk_minimize_to_tray.stateChanged.connect(self._on_settings_changed)
        self.chk_invert_rear_lr.stateChanged.connect(self._on_settings_changed)
        opt_layout.addWidget(self.chk_start_with_windows)
        opt_layout.addWidget(self.chk_start_in_tray)
        opt_layout.addWidget(self.chk_minimize_to_tray)
        opt_layout.addWidget(self.chk_invert_rear_lr)
        right_col.addWidget(self.opt_group)

        # 4. Log View (Right Bottom)
        self.log_group = QGroupBox(tr("grp_log"))
        log_layout = QVBoxLayout(self.log_group)
        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setMaximumBlockCount(300)
        log_layout.addWidget(self.txt_log)
        right_col.addWidget(self.log_group, 1)

        main_layout.addLayout(left_col, 1)
        main_layout.addLayout(right_col, 1)

        # Wrap Dashboard & Curves editor in top-level tabs
        self.tabs = QTabWidget()
        self.tabs.addTab(root, tr("tab_monitor"))

        self.curves_tab = CurvesTabWidget(
            self.curve_mapper,
            profiles=self.cfg.curve_profiles,
            active_profile=self.cfg.active_curve_profile,
            game_profile_map=self.cfg.game_profile_map,
            auto_switch_game=self.cfg.auto_switch_game_profile,
        )
        self.curves_tab.curves_changed.connect(self._on_curves_changed)
        self.tabs.addTab(self.curves_tab, tr("tab_curves"))

        self.setCentralWidget(self.tabs)

    def _build_tray(self):
        self.tray = QSystemTrayIcon(self._icons["disconnected"], self)
        self.tray.setToolTip(f"HybridHeadTracker - {tr('state_waiting')}")
        self.tray.activated.connect(self._on_tray_activated)

        menu = QMenu()
        self.act_status = QAction(tr("tray_status", status=tr("state_waiting")), self)
        self.act_status.setEnabled(False)
        menu.addAction(self.act_status)
        menu.addSeparator()

        self.act_toggle = QAction(tr("tray_toggle"), self)
        self.act_toggle.triggered.connect(self._toggle_window_visibility)
        menu.addAction(self.act_toggle)

        self.act_recenter = QAction(tr("tray_recenter"), self)
        self.act_recenter.triggered.connect(self._recenter_all)
        menu.addAction(self.act_recenter)

        self.act_cal = QAction(tr("tray_calibrate"), self)
        self.act_cal.triggered.connect(lambda: self.worker.send_command("c"))
        menu.addAction(self.act_cal)

        menu.addSeparator()
        self.act_quit = QAction(tr("tray_quit"), self)
        self.act_quit.triggered.connect(self._quit_app)
        menu.addAction(self.act_quit)

        self.tray.setContextMenu(menu)
        self.tray.show()

    def _on_language_changed(self):
        if getattr(self, "_loading", False):
            return
        code = self.cmb_language.currentData() or "en"
        set_language(code)
        self.cfg.language = code
        self.retranslate_ui()
        self._save_current_config()

    def retranslate_ui(self):
        self.tabs.setTabText(0, tr("tab_monitor"))
        self.tabs.setTabText(1, tr("tab_curves"))
        self.status_group.setTitle(tr("grp_monitor"))
        self.conn_group.setTitle(tr("grp_conn"))
        self.cam_group.setTitle(tr("grp_webcam"))
        self.opt_group.setTitle(tr("grp_options"))
        self.log_group.setTitle(tr("grp_log"))

        self.btn_recenter.setText(tr("btn_recenter"))
        self.btn_calibrate.setText(tr("btn_calibrate"))
        self.btn_reconnect.setText(tr("btn_reconnect"))

        self.lbl_conn_mode.setText(tr("lbl_conn_mode"))
        self.cmb_mode.setItemText(0, tr("mode_auto"))
        self.cmb_mode.setItemText(1, tr("mode_usb"))
        self.cmb_mode.setItemText(2, tr("mode_ble"))

        self.lbl_rot_source.setText(tr("lbl_rot_source"))
        self.cmb_rot_source.setItemText(0, tr("rot_device"))
        self.cmb_rot_source.setItemText(1, tr("rot_webcam"))

        self.lbl_saved_ble_title.setText(tr("lbl_saved_ble"))
        self._update_saved_ble_label()
        self.lbl_ble_select_title.setText(tr("lbl_ble_select"))
        self.cmb_ble_devices.setPlaceholderText(tr("ble_placeholder"))
        self.btn_scan_ble.setText(tr("btn_scan_ble"))
        self.btn_save_ble.setText(tr("btn_save_ble"))

        self.lbl_usb_port_title.setText(tr("lbl_usb_port"))
        self.cmb_usb_port.setItemText(0, tr("usb_auto"))
        self.btn_refresh_usb.setText(tr("btn_refresh"))

        self.lbl_output_mode_title.setText(tr("lbl_output_mode"))
        self.cmb_output_mode.setItemText(0, tr("out_both"))
        self.cmb_output_mode.setItemText(1, tr("out_freetrack"))
        self.cmb_output_mode.setItemText(2, tr("out_udp"))
        self.lbl_udp_title.setText(tr("lbl_udp"))

        self.chk_webcam.setText(tr("chk_webcam"))
        self.chk_yaw_drift_fix.setText(tr("chk_yaw_fix"))
        self.lbl_webcam_title.setText(tr("lbl_webcam"))
        self.btn_refresh_cam.setText(tr("btn_search"))
        self.lbl_sens_title.setText(tr("lbl_sens"))
        self.lbl_cam_status_title.setText(tr("lbl_status"))
        if self.lbl_cam_preview.pixmap() is None or self.lbl_cam_preview.pixmap().isNull():
            self.lbl_cam_preview.setText(tr("cam_off"))

        self.lbl_language.setText(tr("lbl_language"))
        self.lbl_hotkey_title.setText(tr("lbl_hotkey"))
        if self.cfg.recenter_binding:
            self.lbl_hotkey.setText(format_binding(self.cfg.recenter_binding))
        else:
            self.lbl_hotkey.setText(tr("hotkey_unset"))
        self.btn_bind_hotkey.setText(tr("btn_bind_hotkey"))
        self.btn_clear_hotkey.setText(tr("btn_clear"))
        self.lbl_smooth_title.setText(tr("lbl_smooth"))
        self.lbl_deadzone_title.setText(tr("lbl_deadzone"))
        self.chk_start_with_windows.setText(tr("chk_win_startup"))
        self.chk_start_in_tray.setText(tr("chk_start_tray"))
        self.chk_minimize_to_tray.setText(tr("chk_min_tray"))
        self.chk_invert_rear_lr.setText(tr("chk_invert_rear"))

        self.act_status.setText(tr("tray_status", status=self._current_status_text))
        self.act_toggle.setText(tr("tray_toggle"))
        self.act_recenter.setText(tr("tray_recenter"))
        self.act_cal.setText(tr("tray_calibrate"))
        self.act_quit.setText(tr("tray_quit"))

        self._last_game_led = ("", "", "")
        self._update_game_led()
        self.curves_tab.retranslate_ui()

    # ---------------- Config Load / Save & Layout ----------------
    def _load_config_into_ui(self):
        self._loading = True
        idx = self.cmb_mode.findData(self.cfg.mode)
        self.cmb_mode.setCurrentIndex(idx if idx >= 0 else 0)

        r_idx = self.cmb_rot_source.findData(self.cfg.rotation_source)
        self.cmb_rot_source.setCurrentIndex(r_idx if r_idx >= 0 else 0)

        self._update_saved_ble_label()
        self._refresh_usb_ports(select_port=self.cfg.usb_port)

        out_idx = self.cmb_output_mode.findData(self.cfg.output_mode)
        self.cmb_output_mode.setCurrentIndex(out_idx if out_idx >= 0 else 0)

        self.edt_udp_host.setText(self.cfg.udp_host)
        self.spn_udp_port.setValue(int(self.cfg.udp_port))

        self.chk_webcam.setChecked(self.cfg.webcam_enabled)
        self.chk_yaw_drift_fix.setChecked(self.cfg.auto_yaw_drift_fix)
        self._populate_camera_combo(select_idx=self.cfg.webcam_index)
        self.spn_cam_sens.setValue(float(self.cfg.webcam_sensitivity))
        cam_active = self.cfg.webcam_enabled or self.cfg.rotation_source == "webcam"
        self.head_view.set_webcam_state(cam_active, False)

        self.lbl_hotkey.setText(format_binding(self.cfg.recenter_binding) if self.cfg.recenter_binding else tr("hotkey_unset"))
        lang_idx = self.cmb_language.findData(self.cfg.language)
        self.cmb_language.setCurrentIndex(lang_idx if lang_idx >= 0 else 0)
        self.spn_smooth.setValue(float(self.cfg.smooth_level))
        self.spn_deadzone.setValue(float(self.cfg.deadzone_deg))
        # Sync checkbox with actual Windows HKCU Run registry entry
        self.cfg.start_with_windows = is_windows_startup_enabled()
        self.chk_start_with_windows.setChecked(self.cfg.start_with_windows)
        self.chk_start_in_tray.setChecked(self.cfg.start_in_tray)
        self.chk_minimize_to_tray.setChecked(self.cfg.minimize_to_tray)
        self.chk_invert_rear_lr.setChecked(self.cfg.invert_rear_lr)
        self._loading = False

    def _save_current_config(self):
        self.cfg.mode = self.cmb_mode.currentData() or "auto"
        self.cfg.rotation_source = self.cmb_rot_source.currentData() or "device"
        self.cfg.usb_port = self.cmb_usb_port.currentData()
        self.cfg.output_mode = self.cmb_output_mode.currentData() or "both"
        self.cfg.udp_host = self.edt_udp_host.text().strip() or "127.0.0.1"
        self.cfg.udp_port = self.spn_udp_port.value()
        self.cfg.webcam_enabled = self.chk_webcam.isChecked()
        self.cfg.auto_yaw_drift_fix = self.chk_yaw_drift_fix.isChecked()
        cam_data = self.cmb_camera.currentData()
        self.cfg.webcam_index = int(cam_data) if cam_data is not None else 0
        self.cfg.webcam_sensitivity = float(self.spn_cam_sens.value())
        self.cfg.smooth_level = float(self.spn_smooth.value())
        self.cfg.deadzone_deg = float(self.spn_deadzone.value())
        self.pacer.set_params(self.cfg.smooth_level, self.cfg.deadzone_deg)
        self.cfg.start_with_windows = self.chk_start_with_windows.isChecked()
        self.cfg.start_in_tray = self.chk_start_in_tray.isChecked()
        self.cfg.minimize_to_tray = self.chk_minimize_to_tray.isChecked()
        self.cfg.invert_rear_lr = self.chk_invert_rear_lr.isChecked()
        self.curve_mapper.set_invert_rear_lr(self.cfg.invert_rear_lr)
        self.cfg.window_geometry = base64.b64encode(self.saveGeometry().data()).decode("ascii")
        self.cfg.window_state = base64.b64encode(self.saveState().data()).decode("ascii")
        self.cfg.curves = self.curve_mapper.to_dict()
        profiles, active_name, game_map, auto_game = self.curves_tab.get_profiles_state()
        self.cfg.curve_profiles = profiles
        self.cfg.active_curve_profile = active_name
        self.cfg.game_profile_map = game_map
        self.cfg.auto_switch_game_profile = auto_game
        save_config(self.cfg)

    def _restore_window_layout(self):
        if self.cfg.window_geometry:
            try:
                geom = QByteArray(base64.b64decode(self.cfg.window_geometry))
                self.restoreGeometry(geom)
            except Exception:
                pass
        if self.cfg.window_state:
            try:
                state = QByteArray(base64.b64decode(self.cfg.window_state))
                self.restoreState(state)
            except Exception:
                pass

    def _update_saved_ble_label(self):
        if self.cfg.ble_address:
            name = self.cfg.ble_name or tr("ble_unknown")
            self.lbl_saved_ble.setText(f"{name}  ({self.cfg.ble_address})")
        else:
            self.lbl_saved_ble.setText(tr("ble_default"))

    def _refresh_usb_ports(self, select_port=None):
        was_loading = getattr(self, "_loading", False)
        self._loading = True
        current = select_port if select_port is not None else self.cmb_usb_port.currentData()
        self.cmb_usb_port.clear()
        self.cmb_usb_port.addItem(tr("usb_auto"), None)
        for dev, desc in list_serial_ports():
            self.cmb_usb_port.addItem(f"{dev} - {desc}", dev)
        if current:
            idx = self.cmb_usb_port.findData(current)
            if idx >= 0:
                self.cmb_usb_port.setCurrentIndex(idx)
        self._loading = was_loading

    def _populate_camera_combo(self, select_idx: int = 0, indices=None):
        was_loading = getattr(self, "_loading", False)
        self._loading = True
        self.cmb_camera.clear()
        cams = indices if indices is not None else [0, 1, 2, 3]
        if select_idx not in cams:
            cams = sorted(set(cams + [select_idx]))
        for idx in cams:
            self.cmb_camera.addItem(tr("cam_item", idx=idx), idx)
        pos = self.cmb_camera.findData(select_idx)
        if pos >= 0:
            self.cmb_camera.setCurrentIndex(pos)
        self._loading = was_loading

    def _refresh_cameras(self):
        self._append_log("연결된 웹캠 검색 중...")
        found = probe_cameras(max_index=5)
        if not found:
            self._append_log("사용 가능한 웹캠을 찾지 못했습니다.")
            found = [0]
        else:
            self._append_log(f"웹캠 검색 완료: {found}")
        current = self.cmb_camera.currentData()
        self._populate_camera_combo(select_idx=current if current in found else found[0], indices=found)

    def _is_webcam_needed(self) -> bool:
        return self.cfg.webcam_enabled or self.cfg.rotation_source == "webcam"

    def _push_settings_to_worker(self, trigger_reconnect: bool):
        if self.cfg.output_mode in ("freetrack", "both"):
            self.freetrack_out.start()
        else:
            self.freetrack_out.stop()

        self.worker.apply_settings(
            mode=self.cfg.mode,
            ble_address=self.cfg.ble_address,
            ble_name=self.cfg.ble_name,
            usb_port=self.cfg.usb_port,
            udp_host=self.cfg.udp_host,
            udp_port=self.cfg.udp_port,
            rotation_source=self.cfg.rotation_source,
            use_webcam_xyz=self.cfg.webcam_enabled,
            auto_yaw_drift_fix=self.cfg.auto_yaw_drift_fix,
            output_mode=self.cfg.output_mode,
            trigger_reconnect=trigger_reconnect,
        )
        self.webcam.configure(
            enabled=self._is_webcam_needed(),
            cam_index=self.cfg.webcam_index,
            sensitivity=self.cfg.webcam_sensitivity,
        )

    # ---------------- Event Handlers ----------------
    def _log_from_worker(self, msg: str):
        self.worker.log_message.emit(msg)

    def _on_output_mode_changed(self):
        if getattr(self, "_loading", False):
            return
        self._save_current_config()
        self._push_settings_to_worker(trigger_reconnect=False)
    def _on_rotation_source_changed(self):
        if getattr(self, "_loading", False):
            return
        self._save_current_config()
        self._push_settings_to_worker(trigger_reconnect=False)
        self.head_view.set_webcam_state(self._is_webcam_needed(), False)
        src_name = "웹캠 (얼굴 추적)" if self.cfg.rotation_source == "webcam" else "XIAO 장치 (BLE/USB)"
        self._append_log(f"회전(Yaw/Pitch/Roll) 소스 변경: {src_name}")

    def _recenter_all(self):
        self.worker.reset_yaw_drift()
        self.worker.send_command("r")
        self.webcam.recenter()
        self.pacer.snap_to_zero()
        self.head_view.set_pose(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        self.curves_tab.update_live_dots(
            0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
            0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        )
        self._append_log("영점 리셋 (X/Y/Z 위치 + Yaw/Pitch/Roll 회전 동시 초기화)")

    def _on_device_recentered(self):
        self.worker.reset_yaw_drift()
        self.webcam.recenter()
        self.pacer.snap_to_zero()
        self.head_view.set_pose(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        self.curves_tab.update_live_dots(
            0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
            0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        )
        self._append_log("장치 리센터 버튼 눌림 (X/Y/Z 위치 + Yaw/Pitch/Roll 회전 동시 초기화)")

    def _on_smooth_changed(self):
        if getattr(self, "_loading", False):
            return
        self._save_current_config()

    def _on_windows_startup_changed(self):
        if getattr(self, "_loading", False):
            return
        enabled = self.chk_start_with_windows.isChecked()
        ok = set_windows_startup(enabled)
        if ok:
            self._append_log("Windows 시작 시 자동 실행 등록됨" if enabled else "Windows 시작 시 자동 실행 해제됨")
        else:
            self._append_log("Windows 시작 프로그램 레지스트리 설정 실패")
            self.chk_start_with_windows.blockSignals(True)
            self.chk_start_with_windows.setChecked(is_windows_startup_enabled())
            self.chk_start_with_windows.blockSignals(False)
        self._save_current_config()

    def _update_smooth_preview(self):
        if not self.isVisible():
            return
        sx, sy, sz, syaw, spitch, sroll = self.pacer.get_current()
        self.head_view.set_pose(sx, sy, sz, syaw, spitch, sroll)

    def _on_webcam_settings_changed(self):
        if getattr(self, "_loading", False):
            return
        self._save_current_config()
        self._push_settings_to_worker(trigger_reconnect=False)
        self.head_view.set_webcam_state(self._is_webcam_needed(), False)

    def _on_webcam_status(self, detected: bool, text: str):
        self.lbl_cam_status.setText(text)
        self.head_view.set_webcam_state(self._is_webcam_needed(), detected)

    def _startup_scan_cameras(self):
        found = probe_cameras(max_index=5)
        self.cameras_probed_signal.emit(found)

    def _on_startup_cameras_probed(self, found: list):
        if not found:
            self._append_log("시작 시 웹캠 스캔: 연결된 웹캠을 찾지 못했습니다.")
            self.webcam.start()
            return
        first_cam = int(found[0])
        self._populate_camera_combo(select_idx=first_cam, indices=found)
        self.cfg.webcam_index = first_cam
        self._save_current_config()
        self.webcam.configure(
            enabled=self._is_webcam_needed(),
            cam_index=self.cfg.webcam_index,
            sensitivity=self.cfg.webcam_sensitivity,
        )
        self.webcam.start()
        self._append_log(f"시작 시 웹캠 자동 스캔 완료: 첫 번째 웹캠 (#{first_cam}) 자동 선택됨 (총 {len(found)}개)")

    def _on_curves_changed(self):
        self._save_current_config()

    def _extract_app_icon(self, exe_path: Optional[str]) -> Optional[QPixmap]:
        if not exe_path or not os.path.exists(exe_path):
            return None
        try:
            icon = self._icon_provider.icon(QFileInfo(exe_path))
            if not icon.isNull():
                return icon.pixmap(20, 20)
        except Exception:
            pass
        return None

    def _apply_detected_app(self, app_name: str, exe_path: Optional[str] = None):
        if exe_path and exe_path != self._last_game_exe_path:
            self._last_game_exe_path = exe_path
            self._game_icon_pixmap = self._extract_app_icon(exe_path)
        elif not app_name:
            self._last_game_exe_path = None
            self._game_icon_pixmap = None

        if app_name == self._last_auto_game:
            self._update_game_led()
            return

        self._last_auto_game = app_name
        if not app_name:
            self.freetrack_out.reset_game_connection()
        switched = self.curves_tab.on_game_detected(app_name)
        if switched:
            if app_name:
                self._append_log(f"실행 앱 자동 인식 ({app_name}) → '{switched}' 전용 커브 자동 적용됨")
            else:
                self._append_log(f"실행 앱 종료 감지 → '{switched}' 커브로 복귀됨")
        self._update_game_led()

    def _update_game_led(self):
        """
        3-state game connection LED:
          - gray  : Target app/game is not running
          - red   : App is running, but not connected or telemetry is not flowing
          - green : App is connected and receiving live 6DoF telemetry
        """
        app_name = self._last_auto_game
        telemetry_ok = (time.monotonic() - self._last_telemetry_ts) <= 1.2

        if not app_name:
            state = "gray"
            main_txt = tr("game_none")
            tab_txt = tr("app_none")
            col = "#94A3B8"
        else:
            if self.cfg.output_mode in ("freetrack", "both"):
                connected = self.freetrack_out.is_game_connected()
            else:
                connected = True

            if connected and telemetry_ok:
                state = "green"
                main_txt = tr("game_conn_stream", app=app_name)
                tab_txt = tr("app_streaming", app=app_name)
                col = "#4ADE80"
            elif connected and not telemetry_ok:
                state = "red"
                main_txt = tr("game_conn_no_telem", app=app_name)
                tab_txt = tr("app_no_signal", app=app_name)
                col = "#F87171"
            else:
                state = "red"
                main_txt = tr("game_running_disc", app=app_name)
                tab_txt = tr("app_disc", app=app_name)
                col = "#F87171"

        icon_key = self._last_game_exe_path or ""
        if (state, main_txt, icon_key) != self._last_game_led:
            self._last_game_led = (state, main_txt, icon_key)
            self.led_game_main.set_state(state)
            self.lbl_game_status.setStyleSheet(f"color: {col}; font-weight: bold;")
            self.lbl_game_status.setText(main_txt)
            if self._game_icon_pixmap is not None and not self._game_icon_pixmap.isNull():
                self.lbl_game_icon_main.setPixmap(self._game_icon_pixmap)
                self.lbl_game_icon_main.show()
            else:
                self.lbl_game_icon_main.clear()
                self.lbl_game_icon_main.hide()
            self.curves_tab.set_game_led(state, tab_txt, self._game_icon_pixmap)

    def _on_freetrack_game_detected(self, game_name: str):
        if not game_name:
            return
        # Normalize well-known TrackIR CSV names into clean short profile names
        low = game_name.lower()
        if "dcs" in low:
            norm = "DCS"
        elif "il-2" in low or "il2" in low:
            norm = "IL-2"
        elif "2024" in low and "flight" in low:
            norm = "FS2024"
        elif "flight simulator" in low:
            norm = "MSFS 2020"
        elif "x-plane" in low:
            norm = "X-Plane"
        elif "war thunder" in low:
            norm = "War Thunder"
        elif "falcon" in low or "bms" in low:
            norm = "Falcon BMS"
        else:
            norm = game_name
        self._freetrack_game = norm

        # Try to find the game's exe path for its icon (running sims or foreground window)
        exe_path = None
        procs = _get_running_processes()
        for exe_name, label in KNOWN_SIM_EXES.items():
            if label == norm and exe_name in procs:
                exe_path = _get_exe_path_from_pid(procs[exe_name])
                break
        if not exe_path:
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            if hwnd:
                cand = _get_exe_path_from_hwnd(hwnd)
                if cand and "hybridheadtracker" not in cand.lower():
                    exe_path = cand
        self._apply_detected_app(norm, exe_path=exe_path)

    def _poll_running_app(self):
        """Detect running flight-sim processes or custom mapped apps (even while Alt-Tabbed)."""
        try:
            procs = _get_running_processes()
            detected = ""
            detected_exe: Optional[str] = None

            # 1. Check built-in known flight simulator executables
            for exe_name, app_label in KNOWN_SIM_EXES.items():
                if exe_name in procs:
                    detected = app_label
                    detected_exe = _get_exe_path_from_pid(procs[exe_name])
                    break

            # 2. Check custom user-mapped app keywords against running exes & foreground title
            if not detected:
                _, _, game_map, _ = self.curves_tab.get_profiles_state()
                fg_title = ""
                hwnd = ctypes.windll.user32.GetForegroundWindow()
                if hwnd:
                    length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
                    if length > 0:
                        buf = ctypes.create_unicode_buffer(length + 1)
                        ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
                        fg_title = buf.value.strip()
                fg_low = fg_title.lower() if "HybridHeadTracker" not in fg_title else ""

                for gk in sorted(game_map.keys(), key=len, reverse=True):
                    gk_low = gk.lower()
                    matched_pid = next((pid for exe, pid in procs.items() if gk_low in exe), None)
                    if matched_pid is not None:
                        detected = gk
                        detected_exe = _get_exe_path_from_pid(matched_pid)
                        break
                    if fg_low and gk_low in fg_low:
                        detected = gk
                        detected_exe = _get_exe_path_from_hwnd(hwnd)
                        break

            # 3. Preserve non-standard TrackIR GameID app; clear known sims once exited
            if not detected:
                if self._freetrack_game and self._freetrack_game not in KNOWN_SIM_EXES.values():
                    detected = self._freetrack_game
                    detected_exe = self._last_game_exe_path
                else:
                    self._freetrack_game = ""

            self._apply_detected_app(detected, exe_path=detected_exe)
        except Exception:
            pass

    def _on_bind_hotkey(self):
        self.btn_bind_hotkey.setEnabled(False)
        self.btn_bind_hotkey.setText(tr("btn_listening"))
        self.lbl_hotkey.setText(tr("hotkey_press_prompt"))
        self.hotkeys.start_capture(timeout_sec=6.0)

    def _on_hotkey_captured(self, binding: dict):
        self.cfg.recenter_binding = binding
        self.lbl_hotkey.setText(format_binding(binding))
        self.btn_bind_hotkey.setEnabled(True)
        self.btn_bind_hotkey.setText(tr("btn_bind_hotkey"))
        self._save_current_config()
        self._append_log(f"Recenter hotkey bound: {format_binding(binding)}")

    def _on_hotkey_capture_timeout(self):
        self.lbl_hotkey.setText(format_binding(self.cfg.recenter_binding) if self.cfg.recenter_binding else tr("hotkey_unset"))
        self.btn_bind_hotkey.setEnabled(True)
        self.btn_bind_hotkey.setText(tr("btn_bind_hotkey"))

    def _on_clear_hotkey(self):
        self.hotkeys.cancel_capture()
        self.hotkeys.set_binding(None)
        self.cfg.recenter_binding = None
        self.lbl_hotkey.setText(tr("hotkey_unset"))
        self.btn_bind_hotkey.setEnabled(True)
        self.btn_bind_hotkey.setText(tr("btn_bind_hotkey"))
        self._save_current_config()
        self._append_log("Recenter hotkey cleared")

    def _on_hotkey_recenter(self):
        self._recenter_all()

    def _on_webcam_pose(self, x: float, y: float, z: float, yaw: float, pitch: float, roll: float):
        use_xyz = self.cfg.webcam_enabled
        rx, ry, rz = (x, y, z) if use_xyz else (0.0, 0.0, 0.0)

        if self.cfg.rotation_source == "webcam":
            self._last_telemetry_ts = time.monotonic()
            mx, my, mz, myaw, mpitch, mroll = self.curve_mapper.map_pose(rx, ry, rz, yaw, pitch, roll)
            self.pacer.set_target(mx, my, mz, myaw, mpitch, mroll)
            sx, sy, sz, syaw, spitch, sroll = self.pacer.get_current()
            self.curves_tab.update_live_dots(rx, ry, rz, yaw, pitch, roll, sx, sy, sz, syaw, spitch, sroll)
        elif self._current_icon_state not in ("usb", "ble") and use_xyz:
            self._last_telemetry_ts = time.monotonic()
            mx, my, mz, _myaw, _mpitch, _mroll = self.curve_mapper.map_pose(rx, ry, rz, 0.0, 0.0, 0.0)
            self.pacer.set_target(mx, my, mz, 0.0, 0.0, 0.0)
            sx, sy, sz, _syaw, _spitch, _sroll = self.pacer.get_current()
            self.curves_tab.update_live_dots(rx, ry, rz, 0.0, 0.0, 0.0, sx, sy, sz, 0.0, 0.0, 0.0)

    def _on_webcam_frame(self, img: QImage):
        if img.isNull():
            self.lbl_cam_preview.setPixmap(QPixmap())
            self.lbl_cam_preview.setText(tr("cam_off"))
            return
        pix = QPixmap.fromImage(img).scaled(
            self.lbl_cam_preview.size(),
            Qt.KeepAspectRatio,
            Qt.SmoothTransformation,
        )
        self.lbl_cam_preview.setPixmap(pix)
    def _on_settings_changed(self):
        if getattr(self, "_loading", False):
            return
        self._save_current_config()
        self._push_settings_to_worker(trigger_reconnect=True)

    def _on_reconnect_clicked(self):
        self._save_current_config()
        self._push_settings_to_worker(trigger_reconnect=True)
        self._append_log("수동 재연결 요청됨")

    def _on_scan_ble(self):
        self.btn_scan_ble.setEnabled(False)
        self.btn_scan_ble.setText(tr("btn_scanning"))
        self.cmb_ble_devices.clear()
        self.worker.scan_ble_async()

    def _on_ble_scan_finished(self, devices: list):
        self.btn_scan_ble.setEnabled(True)
        self.btn_scan_ble.setText(tr("btn_scan_ble"))
        self.cmb_ble_devices.clear()
        if not devices:
            self.cmb_ble_devices.addItem(tr("ble_none"), None)
            return
        for name, addr, rssi in devices:
            self.cmb_ble_devices.addItem(f"{name} [{addr}] ({rssi}dBm)", (name, addr))
        # Pre-select currently saved device if present
        if self.cfg.ble_address:
            for i in range(self.cmb_ble_devices.count()):
                data = self.cmb_ble_devices.itemData(i)
                if data and data[1] == self.cfg.ble_address:
                    self.cmb_ble_devices.setCurrentIndex(i)
                    break

    def _on_save_selected_ble(self):
        data = self.cmb_ble_devices.currentData()
        if not data:
            QMessageBox.information(self, tr("dlg_ble_title"), tr("dlg_ble_msg"))
            return
        name, addr = data
        self.cfg.ble_name = name
        self.cfg.ble_address = addr
        self._update_saved_ble_label()
        self._save_current_config()
        self._push_settings_to_worker(trigger_reconnect=True)
        self._append_log(f"BLE 장치 등록 완료: {name} ({addr})")

    def _on_state_changed(self, state: str, label: str):
        self._current_icon_state = state
        self._current_status_text = label

        icon = self._icons.get(state, self._icons["disconnected"])
        self.setWindowIcon(icon)
        self.tray.setIcon(icon)

        color_map = {
            "usb": "#22C55E",
            "ble": "#3B82F6",
            "connecting": "#F59E0B",
            "disconnected": "#9CA3AF",
        }
        c = color_map.get(state, "#9CA3AF")
        self.lbl_state.setText(f'<span style="color:{c};">●</span> {label}')
        self.head_view.set_connection_state(state)
        self.act_status.setText(tr("tray_status", status=label))
        self.tray.setToolTip(f"HybridHeadTracker\n{label}")

    def _on_telemetry(
        self,
        rx: float, ry: float, rz: float, ryaw: float, rpitch: float, rroll: float,
        mx: float, my: float, mz: float, myaw: float, mpitch: float, mroll: float,
        vbat_mv: int,
    ):
        self._last_telemetry_ts = time.monotonic()
        self.head_view.set_pose(mx, my, mz, myaw, mpitch, mroll)
        self.curves_tab.update_live_dots(rx, ry, rz, ryaw, rpitch, rroll, mx, my, mz, myaw, mpitch, mroll)
        if vbat_mv > 0:
            pct = estimate_battery_percent(vbat_mv)
            val_str = f"{vbat_mv / 1000.0:.2f}V ({pct}%)"
            self.lbl_battery.setText(tr("lbl_battery", val=val_str))
            self.tray.setToolTip(
                f"HybridHeadTracker\n{self._current_status_text}\n{tr('lbl_battery', val=val_str)}"
            )
        else:
            self.lbl_battery.setText(tr("lbl_battery_na"))

    def _append_log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        self.txt_log.appendPlainText(f"[{ts}] {msg}")

    # ---------------- Tray & Window Lifecycle ----------------
    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.DoubleClick:
            self._toggle_window_visibility()

    def _toggle_window_visibility(self):
        if self.isVisible():
            self._save_current_config()
            self.hide()
        else:
            self.showNormal()
            self.activateWindow()
            self.raise_()

    def closeEvent(self, event: QCloseEvent):
        self._save_current_config()
        if not self._quitting and self.chk_minimize_to_tray.isChecked():
            event.ignore()
            self.hide()
            self.tray.showMessage(
                "HybridHeadTracker",
                tr("tray_minimized_msg"),
                QSystemTrayIcon.Information,
                2000,
            )
            return
        self._quitting = True
        self._game_poll_timer.stop()
        self._led_timer.stop()
        self._preview_timer.stop()
        self.pacer.stop()
        self.hotkeys.stop()
        self.webcam.stop()
        self.worker.stop()
        self.freetrack_out.stop()
        self.tray.hide()
        event.accept()
        QApplication.quit()

    def _quit_app(self):
        self._quitting = True
        self._save_current_config()
        self._game_poll_timer.stop()
        self._led_timer.stop()
        self._preview_timer.stop()
        self.pacer.stop()
        self.hotkeys.stop()
        self.webcam.stop()
        self.worker.stop()
        self.freetrack_out.stop()
        self.tray.hide()
        QApplication.quit()


def _terminate_previous_instances(server_name: str):
    """Ask any previously running instance to quit cleanly; force-close stale frozen processes."""
    probe = QLocalSocket()
    probe.connectToServer(server_name)
    if probe.waitForConnected(250):
        probe.write(b"QUIT")
        probe.flush()
        probe.waitForBytesWritten(250)
        probe.waitForDisconnected(1500)
        probe.close()
        time.sleep(0.25)

    # Fallback: if a frozen XIAOHeadTracker.exe is still lingering, terminate other PIDs cleanly
    if getattr(sys, "frozen", False):
        my_pid = os.getpid()
        parent_pid = os.getppid()
        exe_name = os.path.basename(sys.executable)
        try:
            out = subprocess.check_output(
                ["tasklist", "/FI", f"IMAGENAME eq {exe_name}", "/FO", "CSV", "/NH"],
                creationflags=0x08000000,  # CREATE_NO_WINDOW
                text=True,
                errors="ignore",
            )
            for line in out.splitlines():
                parts = [p.strip('"') for p in line.split(",")]
                if len(parts) >= 2 and parts[0].lower() == exe_name.lower():
                    try:
                        pid = int(parts[1])
                        if pid not in (my_pid, parent_pid):
                            subprocess.run(
                                ["taskkill", "/F", "/PID", str(pid)],
                                creationflags=0x08000000,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            )
                    except ValueError:
                        pass
        except Exception:
            pass


def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("HybridHeadTracker")

    # Auto-close any previously running instance before starting fresh
    server_name = "HybridHeadTracker_SingleInstance_v1"
    _terminate_previous_instances(server_name)

    QLocalServer.removeServer(server_name)
    instance_server = QLocalServer()
    instance_server.listen(server_name)

    win = MainWindow()

    def _on_new_instance():
        sock = instance_server.nextPendingConnection()
        cmd = b""
        if sock:
            sock.waitForReadyRead(150)
            cmd = bytes(sock.readAll())
            sock.close()
        if b"QUIT" in cmd:
            win._quit_app()
        else:
            win.showNormal()
            win.activateWindow()
            win.raise_()

    instance_server.newConnection.connect(_on_new_instance)

    if win.cfg.start_in_tray:
        win.hide()
    else:
        win.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
