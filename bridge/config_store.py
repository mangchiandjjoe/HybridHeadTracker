"""Persistent configuration storage for XIAO Head Tracker Windows app."""

import json
import os
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Optional


def get_config_path() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = Path(appdata) / "HybridHeadTracker"
        legacy = Path(appdata) / "XIAOHeadTracker" / "config.json"
    else:
        base = Path.home() / ".hybrid_headtracker"
        legacy = Path.home() / ".xiao_headtracker" / "config.json"
    base.mkdir(parents=True, exist_ok=True)
    cfg_path = base / "config.json"
    # Migrate settings smoothly from previous app name if present
    if not cfg_path.exists() and legacy.exists():
        try:
            shutil.copy2(legacy, cfg_path)
        except OSError:
            pass
    return cfg_path


@dataclass
class AppConfig:
    mode: str = "auto"                  # "auto" | "usb" | "ble"
    ble_address: Optional[str] = None   # Saved BLE device address/MAC
    ble_name: Optional[str] = None      # Saved BLE device friendly name
    usb_port: Optional[str] = None      # None = auto-detect Seeed XIAO (VID 0x2886)
    udp_host: str = "127.0.0.1"
    udp_port: int = 4242
    output_mode: str = "both"           # "both" | "freetrack" (DCS/IL2/FS2024) | "udp"
    rotation_source: str = "device"     # "device" (BLE/USB XIAO) | "webcam"
    webcam_enabled: bool = False
    auto_yaw_drift_fix: bool = True     # Slowly correct XIAO 6-axis Yaw drift using webcam
    webcam_index: int = 0
    webcam_sensitivity: float = 1.0
    start_with_windows: bool = False
    start_in_tray: bool = False
    minimize_to_tray: bool = True
    invert_rear_lr: bool = True         # Smoothly invert X left/right when looking back (|Yaw| > 90 deg)
    language: str = "en"                # "en" | "ko" | "ja" | "zh" | "fr" | "de"
    smooth_level: float = 5.0           # TrackIR Accela smoothing (0.0 = off .. 10.0 = max)
    deadzone_deg: float = 0.30          # Micro-deadzone in degrees (0.0 .. 2.0)
    window_geometry: Optional[str] = None  # Base64 QByteArray from saveGeometry()
    window_state: Optional[str] = None     # Base64 QByteArray from saveState()
    curves: Optional[Dict[str, dict]] = None
    curve_profiles: Optional[Dict[str, Dict[str, dict]]] = None
    active_curve_profile: str = "기본 (Default)"
    auto_switch_game_profile: bool = True
    game_profile_map: Optional[Dict[str, str]] = None
    recenter_binding: Optional[dict] = None


def load_config() -> AppConfig:
    path = get_config_path()
    if not path.exists():
        return AppConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        defaults = asdict(AppConfig())
        filtered = {k: v for k, v in raw.items() if k in defaults}
        return AppConfig(**{**defaults, **filtered})
    except (OSError, json.JSONDecodeError, TypeError):
        return AppConfig()


def save_config(cfg: AppConfig) -> None:
    path = get_config_path()
    try:
        path.write_text(
            json.dumps(asdict(cfg), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass
