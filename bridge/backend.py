"""Background USB/BLE worker with OpenTrack UDP forwarding and BLE device scan."""

import asyncio
import socket
import struct
import threading
import time
from typing import List, Optional, Tuple

import serial
import serial.tools.list_ports
from bleak import BleakClient, BleakScanner
from PySide6.QtCore import QObject, Signal

DEFAULT_DEVICE_NAME = "XIAO-HeadTracker"
NUS_TX_UUID = "6E400003-B5A3-F393-E0A9-E50E24DCCA9E"  # Notify (device -> PC)
NUS_RX_UUID = "6E400002-B5A3-F393-E0A9-E50E24DCCA9E"  # Write  (PC -> device)
SEEED_VID = 0x2886


def list_serial_ports() -> List[Tuple[str, str]]:
    """Returns list of (port_device, description)."""
    return [(p.device, p.description or p.device) for p in serial.tools.list_ports.comports()]


def find_xiao_port(forced_port: Optional[str]) -> Optional[str]:
    if forced_port:
        for p in serial.tools.list_ports.comports():
            if p.device.upper() == forced_port.upper():
                return p.device
        return None
    for p in serial.tools.list_ports.comports():
        if p.vid == SEEED_VID or "XIAO" in (p.description or "").upper():
            return p.device
    return None


def estimate_battery_percent(vbat_mv: int) -> int:
    if vbat_mv <= 0:
        return 0
    # Approximate single-cell LiPo discharge curve (3.30V = 0%, 4.20V = 100%)
    pct = int(round((vbat_mv - 3300) / (4200 - 3300) * 100))
    return max(0, min(100, pct))


class TrackerWorker(QObject):
    # Signals emitted to Qt GUI thread
    state_changed = Signal(str, str)                                 # (icon_state, human_label)
    # Emits raw + mapped poses: (rx, ry, rz, ryaw, rpitch, rroll, mx, my, mz, myaw, mpitch, mroll, vbat_mv)
    telemetry = Signal(
        float, float, float, float, float, float,
        float, float, float, float, float, float,
        int,
    )
    log_message = Signal(str)
    ble_scan_finished = Signal(list)                                 # list of (name, address, rssi)
    button_recentered = Signal()

    def __init__(self, cam_state_provider=None, curve_mapper=None, freetrack_out=None, pacer=None):
        super().__init__()
        self._cam_state_provider = cam_state_provider
        self._curve_mapper = curve_mapper
        self._freetrack_out = freetrack_out
        self._pacer = pacer
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event = threading.Event()
        self._reconnect_flag = False
        self._cmd_queue: List[str] = []
        self._lock = threading.Lock()

        # Runtime settings
        self.mode = "auto"
        self.output_mode = "both"        # "both" | "freetrack" | "udp"
        self.rotation_source = "device"  # "device" | "webcam"
        self.use_webcam_xyz = False
        self.auto_yaw_drift_fix = True
        self.ble_address: Optional[str] = None
        self.ble_name: Optional[str] = None
        self.usb_port: Optional[str] = None
        self.udp_host = "127.0.0.1"
        self.udp_port = 4242

        # Slow complementary Yaw drift correction offset (degrees)
        self._yaw_drift_offset = 0.0

        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._last_ui_emit = 0.0
        self._last_state = ("", "")

    def apply_settings(
        self,
        mode: str,
        ble_address: Optional[str],
        ble_name: Optional[str],
        usb_port: Optional[str],
        udp_host: str,
        udp_port: int,
        rotation_source: str = "device",
        use_webcam_xyz: bool = False,
        auto_yaw_drift_fix: bool = True,
        output_mode: str = "both",
        trigger_reconnect: bool = False,
    ):
        with self._lock:
            self.mode = mode
            self.output_mode = output_mode
            self.rotation_source = rotation_source
            self.use_webcam_xyz = use_webcam_xyz
            self.auto_yaw_drift_fix = auto_yaw_drift_fix
            self.ble_address = ble_address
            self.ble_name = ble_name
            self.usb_port = usb_port
            self.udp_host = udp_host
            self.udp_port = udp_port
            if trigger_reconnect:
                self._reconnect_flag = True

    def reset_yaw_drift(self):
        with self._lock:
            self._yaw_drift_offset = 0.0

    def request_reconnect(self):
        with self._lock:
            self._reconnect_flag = True

    def send_command(self, cmd: str):
        with self._lock:
            self._cmd_queue.append(cmd)

    def send_udp_pose(self, x: float, y: float, z: float, yaw: float, pitch: float, roll: float):
        with self._lock:
            out_mode = self.output_mode
            host = self.udp_host
            port = self.udp_port
        if out_mode in ("freetrack", "both") and self._freetrack_out is not None:
            self._freetrack_out.send(x, y, z, yaw, pitch, roll)
        if out_mode in ("udp", "both"):
            try:
                pkt = struct.pack("<6d", x, y, z, yaw, pitch, roll)
                self._sock.sendto(pkt, (host, port))
            except OSError:
                pass

    def _pop_commands(self) -> List[str]:
        with self._lock:
            cmds = self._cmd_queue[:]
            self._cmd_queue.clear()
            return cmds

    def _consume_reconnect(self) -> bool:
        with self._lock:
            val = self._reconnect_flag
            self._reconnect_flag = False
            return val

    def _get_settings(self):
        with self._lock:
            return (
                self.mode,
                self.ble_address,
                self.ble_name,
                self.usb_port,
                self.udp_host,
                self.udp_port,
            )

    def _emit_state(self, state: str, label: str):
        if (state, label) != self._last_state:
            self._last_state = (state, label)
            self.state_changed.emit(state, label)

    def _handle_line(self, line: str):
        line = line.strip()
        if not line:
            return
        parts = line.split(",")
        if len(parts) < 3:
            return
        try:
            yaw = float(parts[0])
            pitch = float(parts[1])
            roll = float(parts[2])
            vbat_mv = int(parts[3]) if len(parts) >= 4 else 0
            btn = int(parts[4]) if len(parts) >= 5 else 0
        except ValueError:
            return

        if btn == 1:
            self.reset_yaw_drift()
            self.button_recentered.emit()

        # If rotation source is set to webcam, ignore device UDP/telemetry so webcam owns pose
        with self._lock:
            rot_src = self.rotation_source
            use_xyz = self.use_webcam_xyz
            auto_fix = self.auto_yaw_drift_fix
            drift_off = self._yaw_drift_offset
        if rot_src == "webcam":
            return

        x, y, z = 0.0, 0.0, 0.0
        if self._cam_state_provider is not None:
            cam_ok, cx, cy, cz, cam_yaw, cam_pitch, _cam_roll = self._cam_state_provider()
            if use_xyz:
                x, y, z = cx, cy, cz
            # Hybrid complementary Yaw drift correction when facing webcam cleanly
            if auto_fix and cam_ok and abs(cam_yaw) < 25.0 and abs(cam_pitch) < 20.0:
                err = cam_yaw - (yaw + drift_off)
                if abs(err) < 40.0:
                    drift_off += 0.004 * err
                    with self._lock:
                        self._yaw_drift_offset = drift_off

        yaw_corrected = yaw + drift_off

        if self._curve_mapper is not None:
            mx, my, mz, myaw, mpitch, mroll = self._curve_mapper.map_pose(
                x, y, z, yaw_corrected, pitch, roll
            )
        else:
            mx, my, mz, myaw, mpitch, mroll = x, y, z, yaw_corrected, pitch, roll

        if self._pacer is not None:
            self._pacer.set_target(mx, my, mz, myaw, mpitch, mroll)
        else:
            self.send_udp_pose(mx, my, mz, myaw, mpitch, mroll)

        # Throttle UI telemetry updates to ~20Hz while pacer runs at full 120Hz
        now = time.monotonic()
        if now - self._last_ui_emit >= 0.05:
            self._last_ui_emit = now
            sx, sy, sz, syaw, spitch, sroll = (
                self._pacer.get_current() if self._pacer is not None else (mx, my, mz, myaw, mpitch, mroll)
            )
            self.telemetry.emit(
                x, y, z, yaw_corrected, pitch, roll,
                sx, sy, sz, syaw, spitch, sroll,
                vbat_mv,
            )

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_thread, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.5)

    def scan_ble_async(self):
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self._do_ble_scan(), self._loop)

    async def _do_ble_scan(self):
        self.log_message.emit("주변 BLE 장치 검색 중...")
        try:
            discovered = await BleakScanner.discover(timeout=5.0, return_adv=True)
            results = []
            for addr, (dev, adv) in discovered.items():
                name = dev.name or adv.local_name or "(이름 없음)"
                rssi = adv.rssi if adv.rssi is not None else -100
                results.append((name, addr, rssi))
            # Prefer devices containing XIAO / HeadTracker, then strongest RSSI
            results.sort(
                key=lambda item: (
                    0 if ("XIAO" in item[0].upper() or "HEAD" in item[0].upper()) else 1,
                    -item[2],
                )
            )
            self.log_message.emit(f"BLE 검색 완료: {len(results)}개 발견")
            self.ble_scan_finished.emit(results)
        except Exception as e:
            self.log_message.emit(f"BLE 검색 오류: {e}")
            self.ble_scan_finished.emit([])

    def _run_thread(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._main_loop())
        finally:
            self._loop.close()

    async def _main_loop(self):
        self.log_message.emit("백그라운드 트래커 서비스 시작됨")
        while not self._stop_event.is_set():
            self._consume_reconnect()
            mode, ble_addr, ble_name, usb_port, _, _ = self._get_settings()

            if mode == "usb":
                found = find_xiao_port(usb_port)
                if found:
                    await self._run_usb(found)
                else:
                    self._emit_state("disconnected", "USB 장치 대기 중")
                    await self._sleep_interruptible(1.2)
            elif mode == "ble":
                await self._run_ble(ble_addr, ble_name, auto_switch_usb=False, usb_port=None)
            else:  # auto
                found = find_xiao_port(usb_port)
                if found:
                    await self._run_usb(found)
                else:
                    await self._run_ble(ble_addr, ble_name, auto_switch_usb=True, usb_port=usb_port)

        self._emit_state("disconnected", "종료됨")

    async def _sleep_interruptible(self, seconds: float):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self._stop_event.is_set() or self._reconnect_flag:
                return
            await asyncio.sleep(0.1)

    async def _run_usb(self, port: str):
        self._emit_state("connecting", f"USB 연결 중 ({port})")
        try:
            ser = serial.Serial(port, baudrate=115200, timeout=0.05)
        except serial.SerialException as e:
            self.log_message.emit(f"USB 열기 실패 ({port}): {e}")
            self._emit_state("disconnected", "USB 연결 실패")
            await self._sleep_interruptible(1.5)
            return

        self.log_message.emit(f"USB 연결됨: {port}")
        self._emit_state("usb", f"USB 연결됨 ({port})")
        try:
            ser.reset_input_buffer()
            while not self._stop_event.is_set():
                if self._reconnect_flag:
                    break
                for cmd in self._pop_commands():
                    ser.write(cmd.encode("ascii"))
                    self.log_message.emit(f"USB 명령 전송: '{cmd}'")
                raw = await asyncio.to_thread(ser.readline)
                if raw:
                    self._handle_line(raw.decode("ascii", errors="ignore"))
        except (serial.SerialException, OSError):
            self.log_message.emit(f"USB 연결 해제됨: {port}")
        finally:
            try:
                ser.close()
            except OSError:
                pass
        self._emit_state("disconnected", "연결 끊김")

    async def _run_ble(
        self,
        target_addr: Optional[str],
        target_name: Optional[str],
        auto_switch_usb: bool,
        usb_port: Optional[str],
    ):
        label_target = target_name or target_addr or DEFAULT_DEVICE_NAME
        self._emit_state("connecting", f"BLE 검색 중 ({label_target})")

        device = None
        try:
            if target_addr:
                device = await BleakScanner.find_device_by_address(target_addr, timeout=4.0)
            if device is None:
                search_name = target_name or DEFAULT_DEVICE_NAME
                device = await BleakScanner.find_device_by_name(search_name, timeout=4.0)
        except Exception as e:
            self.log_message.emit(f"BLE 스캔 오류: {e}")

        if self._stop_event.is_set() or self._reconnect_flag:
            return

        if device is None:
            self._emit_state("disconnected", f"BLE 미연결 ({label_target} 대기 중)")
            await self._sleep_interruptible(1.5)
            return

        disp = device.name or device.address
        self._emit_state("connecting", f"BLE 연결 중 ({disp})")
        rx_buf = bytearray()

        def on_notify(_handle, data: bytearray):
            rx_buf.extend(data)
            while b"\n" in rx_buf:
                idx = rx_buf.index(b"\n")
                line = rx_buf[:idx].decode("ascii", errors="ignore")
                del rx_buf[: idx + 1]
                self._handle_line(line)

        try:
            async with BleakClient(device, timeout=10.0) as client:
                if not client.is_connected:
                    self._emit_state("disconnected", "BLE 연결 실패")
                    await self._sleep_interruptible(1.2)
                    return

                await client.start_notify(NUS_TX_UUID, on_notify)
                self.log_message.emit(f"BLE 연결됨: {disp} ({device.address})")
                self._emit_state("ble", f"BLE 연결됨 ({disp})")

                while client.is_connected and not self._stop_event.is_set():
                    if self._reconnect_flag:
                        break
                    if auto_switch_usb and find_xiao_port(usb_port):
                        self.log_message.emit("USB 케이블 감지됨 → 유선 모드로 전환")
                        break
                    for cmd in self._pop_commands():
                        try:
                            await client.write_gatt_char(NUS_RX_UUID, cmd.encode("ascii"), response=False)
                            self.log_message.emit(f"BLE 명령 전송: '{cmd}'")
                        except Exception as we:
                            self.log_message.emit(f"BLE 명령 실패: {we}")
                    await asyncio.sleep(0.15)
        except Exception as e:
            self.log_message.emit(f"BLE 연결 끊김: {e}")

        self._emit_state("disconnected", "연결 끊김")
