"""Global Windows keyboard & joystick/HOTAS button listener (SDL2 DirectInput/XInput/HID + Win32)."""

import ctypes
import os
import threading
import time
from typing import Dict, Optional, Set, Tuple

from PySide6.QtCore import QObject, Signal

user32 = ctypes.windll.user32
winmm = ctypes.windll.winmm

JOY_RETURNALL = 0x000000FF
MAX_WINMM_JOYSTICKS = 16
MAX_WINMM_BUTTONS = 32


class JOYINFOEX(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("dwXpos", ctypes.c_uint32),
        ("dwYpos", ctypes.c_uint32),
        ("dwZpos", ctypes.c_uint32),
        ("dwRpos", ctypes.c_uint32),
        ("dwUpos", ctypes.c_uint32),
        ("dwVpos", ctypes.c_uint32),
        ("dwButtons", ctypes.c_uint32),
        ("dwButtonNumber", ctypes.c_uint32),
        ("dwPOV", ctypes.c_uint32),
        ("dwReserved1", ctypes.c_uint32),
        ("dwReserved2", ctypes.c_uint32),
    ]


# Virtual key codes we poll for capture & display
VK_NAMES: Dict[int, str] = {
    0x05: "Mouse4",
    0x06: "Mouse5",
    0x08: "Backspace",
    0x09: "Tab",
    0x0D: "Enter",
    0x13: "Pause",
    0x14: "CapsLock",
    0x1B: "Esc",
    0x20: "Space",
    0x21: "PageUp",
    0x22: "PageDown",
    0x23: "End",
    0x24: "Home",
    0x25: "Left",
    0x26: "Up",
    0x27: "Right",
    0x28: "Down",
    0x2D: "Insert",
    0x2E: "Delete",
    0x6A: "Num *",
    0x6B: "Num +",
    0x6D: "Num -",
    0x6E: "Num .",
    0x6F: "Num /",
    0x90: "NumLock",
    0x91: "ScrollLock",
    0xA0: "LShift",
    0xA1: "RShift",
    0xA2: "LCtrl",
    0xA3: "RCtrl",
    0xA4: "LAlt",
    0xA5: "RAlt",
    0xBA: ";",
    0xBB: "=",
    0xBC: ",",
    0xBD: "-",
    0xBE: ".",
    0xBF: "/",
    0xC0: "`",
    0xDB: "[",
    0xDC: "\\",
    0xDD: "]",
    0xDE: "'",
}
for _i in range(10):
    VK_NAMES[0x30 + _i] = str(_i)
    VK_NAMES[0x60 + _i] = f"Num {_i}"
for _i in range(26):
    VK_NAMES[0x41 + _i] = chr(ord("A") + _i)
for _i in range(1, 13):
    VK_NAMES[0x6F + _i] = f"F{_i}"

POLL_VKS = sorted(VK_NAMES.keys())

HAT_DIR_NAMES = {
    (0, 1): "↑",
    (0, -1): "↓",
    (-1, 0): "←",
    (1, 0): "→",
    (1, 1): "↗",
    (-1, 1): "↖",
    (1, -1): "↘",
    (-1, -1): "↙",
}


def format_binding(binding: Optional[dict]) -> str:
    if not binding:
        return "미지정"
    btype = binding.get("type")
    if btype == "key":
        vk = int(binding.get("vk", 0))
        return f"키보드: {VK_NAMES.get(vk, f'VK_{vk}')}"
    if btype == "joy":
        name = binding.get("joy_name")
        jid = int(binding.get("joy_id", 0))
        btn = int(binding.get("button", 0))
        prefix = name[:18] if name else f"조이스틱 #{jid + 1}"
        return f"{prefix}: 버튼 {btn + 1}"
    if btype == "joy_hat":
        name = binding.get("joy_name")
        jid = int(binding.get("joy_id", 0))
        hat = int(binding.get("hat", 0))
        val = tuple(binding.get("value", (0, 1)))
        dstr = HAT_DIR_NAMES.get(val, str(val))
        prefix = name[:18] if name else f"조이스틱 #{jid + 1}"
        return f"{prefix}: Hat {hat + 1} {dstr}"
    return "미지정"


def _is_vk_down(vk: int) -> bool:
    return (user32.GetAsyncKeyState(vk) & 0x8000) != 0


def _read_winmm_buttons(joy_id: int) -> Optional[int]:
    info = JOYINFOEX()
    info.dwSize = ctypes.sizeof(JOYINFOEX)
    info.dwFlags = JOY_RETURNALL
    if winmm.joyGetPosEx(joy_id, ctypes.byref(info)) == 0:
        return int(info.dwButtons)
    return None


class GlobalHotkeyListener(QObject):
    """
    Polls global Windows keyboard + SDL2 DirectInput/XInput/HID joysticks
    (supports 128+ buttons, POV Hats, USB hot-plug, and fullscreen games in background).
    """

    recenter_triggered = Signal()
    captured = Signal(dict)
    capture_timeout = Signal()
    log_message = Signal(str)

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._binding: Optional[dict] = None
        self._capturing = False
        self._capture_deadline = 0.0
        self._need_snapshot = False

    def set_binding(self, binding: Optional[dict]):
        with self._lock:
            self._binding = dict(binding) if binding else None

    def start_capture(self, timeout_sec: float = 8.0):
        with self._lock:
            self._capture_deadline = time.monotonic() + timeout_sec
            self._need_snapshot = True
            self._capturing = True

    def cancel_capture(self):
        with self._lock:
            self._capturing = False
            self._need_snapshot = False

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

    def _run(self):
        # Initialize SDL2 joystick subsystem inside this dedicated background thread
        pg = None
        sdl_joys: Dict[int, object] = {}  # instance_id -> pygame.joystick.Joystick

        try:
            os.environ["SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS"] = "1"
            os.environ["SDL_AUDIODRIVER"] = "dummy"
            import pygame

            pygame.display.init()
            pygame.joystick.init()
            pg = pygame
        except Exception as e:
            self.log_message.emit(f"SDL2 조이스틱 초기화 실패 (WinMM 대체 사용): {e}")
            pg = None

        def sync_sdl_joysticks(announce: bool = True):
            if pg is None:
                return
            current_ids = set()
            count = pg.joystick.get_count()
            for idx in range(count):
                try:
                    j = pg.joystick.Joystick(idx)
                    if not j.get_init():
                        j.init()
                    iid = j.get_instance_id()
                    current_ids.add(iid)
                    if iid not in sdl_joys:
                        sdl_joys[iid] = j
                        if announce:
                            self.log_message.emit(
                                f"조이스틱 감지됨: {j.get_name()} "
                                f"(버튼 {j.get_numbuttons()}개, Hat {j.get_numhats()}개)"
                            )
                except Exception:
                    pass
            # Clean up unplugged joysticks
            for iid in list(sdl_joys.keys()):
                if iid not in current_ids:
                    old = sdl_joys.pop(iid)
                    if announce:
                        try:
                            self.log_message.emit(f"조이스틱 연결 해제됨: {old.get_name()}")
                        except Exception:
                            pass

        def snapshot_all() -> Tuple[Set[int], Dict[int, Tuple[Tuple[bool, ...], Tuple[Tuple[int, int], ...]]], Dict[int, int]]:
            keys = {vk for vk in POLL_VKS if _is_vk_down(vk)}
            sdl_state: Dict[int, Tuple[Tuple[bool, ...], Tuple[Tuple[int, int], ...]]] = {}
            if pg is not None:
                for iid, j in list(sdl_joys.items()):
                    try:
                        btns = tuple(bool(j.get_button(b)) for b in range(j.get_numbuttons()))
                        hats = tuple(tuple(j.get_hat(h)) for h in range(j.get_numhats()))
                        sdl_state[iid] = (btns, hats)
                    except Exception:
                        pass
            winmm_state: Dict[int, int] = {}
            if pg is None:
                for jid in range(MAX_WINMM_JOYSTICKS):
                    m = _read_winmm_buttons(jid)
                    if m is not None:
                        winmm_state[jid] = m
            return keys, sdl_state, winmm_state

        def find_matching_sdl_joy(binding: dict):
            target_guid = binding.get("joy_guid")
            target_name = binding.get("joy_name")
            target_id = int(binding.get("joy_id", 0))
            joys = list(sdl_joys.values())
            if not joys:
                return None
            if target_guid:
                for j in joys:
                    try:
                        if j.get_guid() == target_guid:
                            return j
                    except Exception:
                        pass
            if target_name:
                for j in joys:
                    try:
                        if j.get_name() == target_name:
                            return j
                    except Exception:
                        pass
            if 0 <= target_id < len(joys):
                return joys[target_id]
            return None

        if pg is not None:
            pg.event.pump()
            sync_sdl_joysticks(announce=True)

        init_keys: Set[int] = set()
        init_sdl: Dict[int, Tuple[Tuple[bool, ...], Tuple[Tuple[int, int], ...]]] = {}
        init_winmm: Dict[int, int] = {}

        prev_active = False
        last_trigger = 0.0
        last_rescan = time.monotonic()

        try:
            while not self._stop_event.is_set():
                now = time.monotonic()

                # Pump SDL2 events for background joystick updates & USB hot-plugging
                if pg is not None:
                    hotplug = False
                    for ev in pg.event.get():
                        if ev.type in (pg.JOYDEVICEADDED, pg.JOYDEVICEREMOVED):
                            hotplug = True
                    if hotplug or (now - last_rescan) >= 2.5:
                        last_rescan = now
                        sync_sdl_joysticks(announce=True)

                with self._lock:
                    capturing = self._capturing
                    deadline = self._capture_deadline
                    need_snap = self._need_snapshot
                    self._need_snapshot = False
                    binding = self._binding

                if capturing:
                    if need_snap:
                        init_keys, init_sdl, init_winmm = snapshot_all()

                    if now >= deadline:
                        with self._lock:
                            self._capturing = False
                        self.capture_timeout.emit()
                        time.sleep(0.02)
                        continue

                    found: Optional[dict] = None

                    # 1. Check newly pressed keyboard keys (Esc cancels)
                    for vk in POLL_VKS:
                        if _is_vk_down(vk) and vk not in init_keys:
                            if vk == 0x1B:
                                with self._lock:
                                    self._capturing = False
                                self.capture_timeout.emit()
                                found = None
                                break
                            found = {"type": "key", "vk": vk}
                            break

                    # 2. Check newly pressed SDL2 joystick buttons & POV hats (supports 128+ buttons)
                    if found is None and pg is not None:
                        for idx, (iid, j) in enumerate(list(sdl_joys.items())):
                            try:
                                prev_btns, prev_hats = init_sdl.get(iid, ((), ()))
                                nbtn = j.get_numbuttons()
                                for b in range(nbtn):
                                    is_down = bool(j.get_button(b))
                                    was_down = prev_btns[b] if b < len(prev_btns) else False
                                    if is_down and not was_down:
                                        found = {
                                            "type": "joy",
                                            "joy_id": idx,
                                            "joy_guid": j.get_guid(),
                                            "joy_name": j.get_name(),
                                            "button": b,
                                        }
                                        break
                                if found is not None:
                                    break

                                nhat = j.get_numhats()
                                for h in range(nhat):
                                    val = tuple(j.get_hat(h))
                                    prev_val = prev_hats[h] if h < len(prev_hats) else (0, 0)
                                    if val != (0, 0) and val != prev_val:
                                        found = {
                                            "type": "joy_hat",
                                            "joy_id": idx,
                                            "joy_guid": j.get_guid(),
                                            "joy_name": j.get_name(),
                                            "hat": h,
                                            "value": [val[0], val[1]],
                                        }
                                        break
                                if found is not None:
                                    break
                            except Exception:
                                pass

                    # 3. WinMM fallback if SDL2 unavailable
                    if found is None and pg is None:
                        for jid in range(MAX_WINMM_JOYSTICKS):
                            mask = _read_winmm_buttons(jid)
                            if mask is None:
                                continue
                            newly = mask & (~init_winmm.get(jid, 0))
                            if newly:
                                for b in range(MAX_WINMM_BUTTONS):
                                    if newly & (1 << b):
                                        found = {"type": "joy", "joy_id": jid, "button": b}
                                        break
                            if found is not None:
                                break

                    if found is not None:
                        with self._lock:
                            self._capturing = False
                            self._binding = found
                        prev_active = True
                        last_trigger = now
                        self.captured.emit(found)

                    time.sleep(0.015)
                    continue

                # Normal global monitoring mode
                active = False
                if binding:
                    btype = binding.get("type")
                    if btype == "key":
                        active = _is_vk_down(int(binding.get("vk", 0)))
                    elif btype == "joy":
                        if pg is not None:
                            j = find_matching_sdl_joy(binding)
                            if j is not None:
                                btn = int(binding.get("button", 0))
                                try:
                                    if 0 <= btn < j.get_numbuttons():
                                        active = bool(j.get_button(btn))
                                except Exception:
                                    pass
                        else:
                            mask = _read_winmm_buttons(int(binding.get("joy_id", 0)))
                            if mask is not None:
                                active = (mask & (1 << int(binding.get("button", 0)))) != 0
                    elif btype == "joy_hat" and pg is not None:
                        j = find_matching_sdl_joy(binding)
                        if j is not None:
                            hat = int(binding.get("hat", 0))
                            target_val = tuple(binding.get("value", (0, 1)))
                            try:
                                if 0 <= hat < j.get_numhats():
                                    active = tuple(j.get_hat(hat)) == target_val
                            except Exception:
                                pass

                if active and not prev_active and (now - last_trigger) >= 0.30:
                    last_trigger = now
                    self.recenter_triggered.emit()
                prev_active = active

                time.sleep(0.015)
        finally:
            if pg is not None:
                try:
                    pg.quit()
                except Exception:
                    pass
