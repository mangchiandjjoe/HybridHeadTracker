"""
OpenTrack UDP Bridge for XIAO nRF52840 Sense Head Tracker.

Supports BOTH wired USB Serial and wireless BLE (Nordic UART Service).
In 'auto' mode (default), prefers USB Serial when plugged in (play while charging)
and automatically falls back to BLE when unplugged.

Usage:
  python opentrack_bridge.py                 # auto (USB preferred, fallback BLE)
  python opentrack_bridge.py --mode usb      # wired USB only
  python opentrack_bridge.py --mode ble      # wireless BLE only
  python opentrack_bridge.py --port COM5     # force specific serial port
  python opentrack_bridge.py --udp-port 4242 # OpenTrack UDP port (default 4242)
"""

import argparse
import asyncio
import socket
import struct
import sys
import time
from typing import Optional

import serial
import serial.tools.list_ports
from bleak import BleakClient, BleakScanner

DEVICE_NAME = "XIAO-HeadTracker"
NUS_TX_UUID = "6E400003-B5A3-F393-E0A9-E50E24DCCA9E"  # Notify (device -> PC)
NUS_RX_UUID = "6E400002-B5A3-F393-E0A9-E50E24DCCA9E"  # Write  (PC -> device)

# Seeed XIAO nRF52840 USB VID
SEEED_VID = 0x2886


class OpenTrackSender:
    def __init__(self, host: str, port: int):
        self.addr = (host, port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.last_status_time = 0.0

    def send(self, yaw: float, pitch: float, roll: float):
        # OpenTrack UDP protocol: 6 little-endian IEEE 754 doubles (X, Y, Z, Yaw, Pitch, Roll)
        packet = struct.pack("<6d", 0.0, 0.0, 0.0, yaw, pitch, roll)
        self.sock.sendto(packet, self.addr)

    def handle_line(self, line: str, transport: str):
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

        self.send(yaw, pitch, roll)

        now = time.monotonic()
        if btn == 1:
            print(f"[{transport}] Recenter button pressed!")
        if now - self.last_status_time >= 1.0:
            self.last_status_time = now
            vbat_str = f"{vbat_mv / 1000.0:.2f}V" if vbat_mv > 0 else "N/A"
            print(
                f"[{transport}] Y={yaw:7.2f}  P={pitch:7.2f}  R={roll:7.2f}  | BAT={vbat_str}",
                end="\r",
                flush=True,
            )


def find_xiao_port(forced_port: Optional[str]) -> Optional[str]:
    if forced_port:
        return forced_port
    for p in serial.tools.list_ports.comports():
        if p.vid == SEEED_VID or "XIAO" in (p.description or "").upper():
            return p.device
    return None


async def run_usb(sender: OpenTrackSender, forced_port: Optional[str], stop_on_missing: bool) -> bool:
    port = find_xiao_port(forced_port)
    if not port:
        return False

    print(f"\n[USB] Connecting to {port}...")
    try:
        ser = serial.Serial(port, baudrate=115200, timeout=0.1)
    except serial.SerialException as e:
        print(f"[USB] Open failed: {e}")
        return False

    try:
        ser.reset_input_buffer()
        print(f"[USB] Connected ({port}). Streaming to {sender.addr[0]}:{sender.addr[1]}")
        while True:
            raw = await asyncio.to_thread(ser.readline)
            if raw:
                sender.handle_line(raw.decode("ascii", errors="ignore"), "USB")
    except (serial.SerialException, OSError):
        print("\n[USB] Disconnected.")
    finally:
        ser.close()
    return not stop_on_missing


async def run_ble(sender: OpenTrackSender, check_usb_port: Optional[str], auto_switch_usb: bool):
    print(f"\n[BLE] Scanning for '{DEVICE_NAME}'...")
    device = await BleakScanner.find_device_by_name(DEVICE_NAME, timeout=5.0)
    if not device:
        print(f"[BLE] '{DEVICE_NAME}' not found. Make sure it is powered on.")
        return

    print(f"[BLE] Found {device.name} ({device.address}). Connecting...")
    rx_buf = bytearray()

    def on_notify(_handle, data: bytearray):
        rx_buf.extend(data)
        while b"\n" in rx_buf:
            idx = rx_buf.index(b"\n")
            line = rx_buf[:idx].decode("ascii", errors="ignore")
            del rx_buf[: idx + 1]
            sender.handle_line(line, "BLE")

    try:
        async with BleakClient(device, timeout=10.0) as client:
            if not client.is_connected:
                print("[BLE] Connection failed.")
                return
            await client.start_notify(NUS_TX_UUID, on_notify)
            print(f"[BLE] Connected. Streaming to {sender.addr[0]}:{sender.addr[1]}")
            while client.is_connected:
                if auto_switch_usb and find_xiao_port(check_usb_port):
                    print("\n[AUTO] USB cable detected — switching to wired USB mode!")
                    return
                await asyncio.sleep(0.5)
    except Exception as e:
        print(f"\n[BLE] Disconnected / error: {e}")


async def main():
    parser = argparse.ArgumentParser(description="XIAO nRF52840 Sense -> OpenTrack UDP Bridge")
    parser.add_argument("--mode", choices=["auto", "usb", "ble"], default="auto", help="Connection mode")
    parser.add_argument("--port", default=None, help="Force specific USB COM port (e.g. COM5)")
    parser.add_argument("--host", default="127.0.0.1", help="OpenTrack UDP host (default 127.0.0.1)")
    parser.add_argument("--udp-port", type=int, default=4242, help="OpenTrack UDP port (default 4242)")
    args = parser.parse_args()

    sender = OpenTrackSender(args.host, args.udp_port)
    print(f"OpenTrack UDP target: {args.host}:{args.udp_port} | mode={args.mode}")
    print("Press Ctrl+C to exit.")

    while True:
        if args.mode == "usb":
            connected = await run_usb(sender, args.port, stop_on_missing=False)
            if not connected:
                print("[USB] Waiting for XIAO USB device...")
                await asyncio.sleep(1.5)
        elif args.mode == "ble":
            await run_ble(sender, args.port, auto_switch_usb=False)
            await asyncio.sleep(1.0)
        else:  # auto: prefer USB (wired + charging), fallback to BLE
            if find_xiao_port(args.port):
                await run_usb(sender, args.port, stop_on_missing=False)
            else:
                await run_ble(sender, args.port, auto_switch_usb=True)
            await asyncio.sleep(1.0)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(0)
