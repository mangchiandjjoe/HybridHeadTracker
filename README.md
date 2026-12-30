# HybridHeadTracker

A **6DoF hybrid head-tracking system** for flight simulators (**DCS World, IL-2 Sturmovik, Microsoft Flight Simulator 2020/2024, X-Plane, Falcon BMS, War Thunder**, and OpenTrack-compatible games).

Combines a **Seeed Studio XIAO nRF52840 Sense** (100 Hz ultra-low-latency rotation over BLE or wired USB) with a **PC webcam** (`MediaPipe Face Landmarker` 478-point 3D pose estimation for `X, Y, Z` translation and optional standalone 6DoF rotation), plus a **Windows system-tray desktop app** with **direct TrackIR / FreeTrack output** — no OpenTrack required.

---

## Features

- **Hybrid 6DoF Tracking**
  - **Rotation (`Yaw, Pitch, Roll`)**: Choose between **XIAO nRF52840 Sense** (BLE / USB, 100 Hz) or **Webcam (MediaPipe 478-landmark 3D transformation matrix)**.
  - **Translation (`X, Y, Z`)**: Webcam 6DoF position tracking with live mirrored preview overlay.
  - **Automatic Yaw Drift Correction**: Slowly corrects the 6-axis IMU's Yaw drift using the webcam when looking forward.
  - **Play While Charging**: Seamless auto-switching between wired USB (charging) and wireless BLE.
- **Direct Game Output (No OpenTrack Needed)**
  - Built-in **TrackIR / FreeTrack (`FT_SharedMem` + `NPClient64.dll`)** output for DCS, IL-2, MSFS 2020/2024, X-Plane, Falcon BMS, War Thunder, and 700+ games.
  - Optional **OpenTrack UDP (`127.0.0.1:4242`)** output or simultaneous dual output.
- **TrackIR-Style Smoothing & 3D Monitor**
  - **120 Hz Accela nonlinear smoother** with configurable smoothing and micro-deadzone.
  - 3-sample median filter + slew-rate spike rejection + orthonormal matrix validation.
  - Real-time **3D pilot head monitor** inside a perspective cockpit grid with dynamic HUD readouts.
  - Smooth rear-view left/right (`X`) auto-inversion when `|Yaw| > 90°`.
- **Interactive Asymmetric Curves & Per-App Profiles**
  - FaceTrackNoIR-style **joined dual curves**: Left|Right side-by-side (`Yaw`, `Roll`, `X`, `Z`) and Up/Down stacked (`Pitch`, `Y`) with independent or symmetric editing.
  - **Per-app automatic profile switching**: Detects running flight sims automatically, loads each app's saved curve, and auto-saves edits to that app's dedicated profile.
  - **3-state connection LED + detected app `.exe` icon** (Gray = not running, Red = running/disconnected, Green = connected & streaming).
- **Windows Desktop Quality of Life**
  - **Global Keyboard & Joystick/HOTAS recenter hotkey** via SDL2 (`DirectInput` / `XInput` / POV Hats / up to 128+ buttons) — works even in fullscreen games.
  - **System tray icon** with live connection color, battery voltage/% tooltip, and quick Recenter / Calibrate menu.
  - **Start with Windows**, **Start in tray**, **Minimize to tray on close**, window layout persistence, and **auto-replace previous instance** on launch.
  - **6-language UI**: English (default), 한국어, 日本語, 中文, Français, Deutsch.

---

## Project Structure

```text
.
├── xiao_headtracker/
│   └── xiao_headtracker.ino   # Arduino firmware (500 dps gyro, ZUPT auto-bias, Madgwick 6-axis, BLE + USB)
└── bridge/
    ├── app.py                 # PySide6 Windows GUI & system-tray application
    ├── backend.py             # Async USB/BLE worker + OpenTrack UDP / FreeTrack dispatcher
    ├── webcam_tracker.py      # MediaPipe 478-landmark 3D matrix + One-Euro filter tracker
    ├── smoother.py            # 120 Hz Accela nonlinear smoother & output pacer
    ├── curves.py              # Joined dual response curve engine & per-app profile manager
    ├── head_widget.py         # Pure-QPainter 3D pilot head viewport
    ├── hotkeys.py             # Global keyboard & SDL2 joystick/HOTAS listener
    ├── freetrack_output.py    # Direct TrackIR / FreeTrack shared memory writer
    ├── config_store.py        # Persistent JSON config (%APPDATA%\HybridHeadTracker\config.json)
    ├── icons.py               # Dynamic status tray icon & 3-state LED indicator
    ├── i18n.py                # Dynamic JSON locale loader
    ├── locales/               # Translation resource files (en, ko, ja, zh, fr, de)
    ├── models/                # Bundled MediaPipe face_landmarker.task model
    ├── freetrack/             # Open-source FreeTrack/NPClient shims & supported games CSV
    ├── requirements.txt       # Python dependencies
    └── build_exe.bat          # One-click PyInstaller single-file build script
```

---

## Webcam vs. XIAO (BLE / USB) vs. Hybrid Comparison

| Feature | Webcam Only (MediaPipe 478) | XIAO Sense Only (BLE / USB) | Hybrid Mode *(Recommended)* |
| :--- | :--- | :--- | :--- |
| **Latency** | `~40–80 ms` (exposure + inference) | **`~10–15 ms` (100 Hz)** | **`~10–15 ms` rotation** + smooth `X, Y, Z` |
| **Fast Head Turns (Dogfights)** | Slight lag or edge loss | **Crisp and rock-solid** | **Crisp and rock-solid** |
| **Low Light / Obstructions** | Sensitive to lighting or hands | **Works in complete darkness** | Rotation stays locked; `X, Y, Z` holds smoothly |
| **Yaw Drift** | **None (0°)** | Slow 6-axis drift over time | **Auto-corrected by webcam** |
| **Translation (`X, Y, Z`)** | **Full 6DoF** | Not available (3DoF rotation only) | **Full 6DoF** |
| **CPU Usage** | `~3–8%` continuous | **~0.1%** | `~3–8%` |
| **Hardware on Headset** | **None required** | Compact clip + battery | Compact clip + battery |

- **Best quality (closest to TrackIR 5)**: Use **Hybrid Mode** — XIAO handles ultra-low-latency `Yaw / Pitch / Roll` while the webcam provides `X / Y / Z` translation and gently cancels long-term Yaw drift.
- **Zero-hardware convenience**: Use **Webcam Only** — ideal for well-lit setups, general aviation, and airline flying (MSFS 2020/2024, X-Plane) before building the XIAO hardware.

---

## Hardware Setup (XIAO nRF52840 Sense)

![XIAO nRF52840 Sense Wiring Diagram](docs/wiring-diagram.svg)

| Component | Connection | Notes |
| :--- | :--- | :--- |
| **3.7V LiPo Battery** (150–300 mAh) | Bottom `BAT+` / `BAT-` pads | Protected (PCM) battery recommended |
| **Power Switch** (SPDT slide/toggle) | In series between Battery `(+)` and `BAT+` | Keep **ON** while charging over USB or playing while charging |
| **Recenter Button** (tactile switch) | `D0` ↔ `GND` (`INPUT_PULLUP`) | Short press: recenter · Hold 2s: recalibrate gyro bias |

### Flashing the Firmware (Arduino IDE)

1. Add the Seeed board index URL in **File → Preferences → Additional Boards Manager URLs**:
   ```text
   https://files.seeedstudio.com/arduino/package_seeeduino_boards_index.json
   ```
2. Install **Seeed nRF52 Boards** (non-mbed) from Boards Manager.
3. Install **Seeed Arduino LSM6DS3** from Library Manager (the only external library required).
4. Select **Seeed XIAO nRF52840 Sense**.
5. Set `MOUNT_SIDE` (`MOUNT_RIGHT`, `MOUNT_LEFT`, or `MOUNT_TOP`) and `ENABLE_100MA_CHARGE` (`1` for ≥150 mAh batteries, `0` for 50 mAh default) at the top of [xiao_headtracker.ino](xiao_headtracker/xiao_headtracker.ino), then upload.

### Onboard RGB LED Status

- **Blue slow blink**: BLE advertising (waiting for connection)
- **Green heartbeat**: Connected via USB or BLE and streaming
- **Red rapid blink**: Gyro bias calibration (keep headset still for ~2 seconds)
- **Cyan flash**: Recenter triggered

---

## Running & Building the Windows App

### Run from Source

```powershell
cd bridge
pip install -r requirements.txt
python app.py
```

### Build Standalone `.exe`

Run [build_exe.bat](bridge/build_exe.bat) to generate `bridge\dist\HybridHeadTracker.exe`.

---

## Quick Start

1. Launch `HybridHeadTracker.exe` (first available webcam is auto-scanned and selected).
2. Choose your **Rotation (Y/P/R)** source (`XIAO Device (BLE / USB)` or `Webcam (Face Tracking)`).
3. Leave **Output Mode** on **Direct Game (DCS/IL-2/FS2024) + UDP** (no OpenTrack needed), or switch to UDP-only if you prefer OpenTrack.
4. Bind a keyboard key or joystick/HOTAS button under **Options & Recenter Hotkey**, look straight ahead, and press **Recenter**.
5. Launch DCS / IL-2 / MSFS 2024 — the app LED turns **Green**, displays the game's icon, and automatically loads/saves that game's dedicated curve profile.

---

## Adding a New Language

The 6 default languages (`en`, `ko`, `ja`, `zh`, `fr`, `de`) are **bundled inside `HybridHeadTracker.exe` by default** — no external `locales/` folder is required to use them.

To add a new language (or override existing translations) without rebuilding the executable:

1. Copy [bridge/locales/en.json](bridge/locales/en.json) to a new file named with its language code (for example, `es.json`).
2. Update the `"_meta"` block and translate the string values (keep placeholders such as `{app}`, `{val}`, `{idx}`, and `{status}` intact):
   ```json
   {
     "_meta": {
       "code": "es",
       "name": "Español"
     },
     "tab_monitor": "Monitor && Conexión",
     "tab_curves": "Curvas"
   }
   ```
3. Place the file in a `locales/` folder:
   - **Packaged `.exe`**: `<folder containing HybridHeadTracker.exe>\locales\es.json`
   - **Running from source**: `bridge/locales/es.json`
4. Restart `HybridHeadTracker`. The new language appears automatically in the **Language** dropdown under **Options & Recenter Hotkey**.

> **Tip:** Placing a modified copy of a built-in file (for example, `locales/ko.json`) next to `HybridHeadTracker.exe` automatically overrides only the keys defined in that file while falling back to the built-in strings for any omitted keys.

---

## Configuration

Settings and per-app curve profiles are stored automatically at:

```text
%APPDATA%\HybridHeadTracker\config.json
```

---

## Acknowledgements

- [opentrack](https://github.com/opentrack/opentrack) for the open-source FreeTrack / NPClient shim libraries and game ID table.
- [FaceTrackNoIR](https://facetracknoir.sourceforge.net/home/default.htm) for response curve design inspiration.
- [MediaPipe](https://developers.google.com/mediapipe) for the 478-landmark Face Landmarker model.
